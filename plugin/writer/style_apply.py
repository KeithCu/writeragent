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
"""Writer tools that apply styles and direct formatting to text ranges.

Includes ``apply_style``, ``style_format_text``, their target resolution
(``target_cursors``), and the shared undo/review wrapper (``apply_to_cursors``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Iterable, Literal, NamedTuple, cast

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext
    from plugin.writer.edit_review import EditReviewSession

from plugin.doc.compound_undo import next_agent_edit_undo_title
from plugin.doc.undo import commit_or_rollback_mutation
from plugin.doc.text_helpers import (
    PROPERTY_READONLY,
    TrackedDeletions,
    cursor_spanning_range,
    is_text_table,
    iter_elements,
    iter_elements_limited,
    reset_properties_to_default,
    set_paragraph_background,
    visible_portions,
)
from plugin.framework.errors import make_tool_error, reraise_if_disposed, uno_read
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
from plugin.framework.tool import ToolBase
from plugin.writer.recorded_edit import (
    edit_is_recorded,
    flag_style_unreviewed,
    flag_tracked,
    format_overlaps_foreign_insertion,
    paragraph_redline_author,
    run_in_review_session,
)
from plugin.writer.record_changes import is_recording_changes
from . import replace_refusals, search_find, search_miss
from . import search_normalize, search_options
from .edit_locks import EditLock, append_locked_matches_note
from .paragraph_style_apply import (
    CAPTURE_PORTION_LIMIT,
    FONT_NAME_PROPERTIES,
    REVERT_PARA_PROPERTIES,
    ParagraphStyleApplyReport,
    apply_paragraph_style_preserving_direct_char,
    expand_to_full_paragraphs,
    flag_foreign_insertion,
    flag_stacked_format_redlines,
    is_text_property,
    paragraph_revert_states,
    record_paragraph_formats,
    touched_paragraphs,
    unrestorable_note,
)
from plugin.writer.table_protection import edit_lock
from plugin.writer.specialized_base import INSERT_TARGETS, ToolWriterStyleBase, enum_param
from .style_values import convert_direct_properties, schema_prop_value, set_cursor_properties
from .styles import (
    NO_CHAR_STYLE_NAME,
    ROOT_CHAR_STYLE,
    TEXT_STYLE_FAMILIES,
    close_style_names,
    font_not_installed_warning,
    missing_style_error,
)
from .target_resolver import covering_cursors, resolve_target_cursor


def _unsupported_property_error(
    info: Any,
    names: Iterable[str],
) -> dict[str, Any] | None:
    """Validate property names against *info* (XPropertySetInfo) before mutating.

    SwUnoCursorHelper::SetPropertyValues queues unknown and read-only names and
    throws only after applying earlier valid properties, so validate up front.
    """
    unknown: list[str] = []
    readonly: list[str] = []
    for name in names:
        if not info.hasPropertyByName(name):
            unknown.append(name)
            continue
        prop = info.getPropertyByName(name)
        if prop.Attributes & PROPERTY_READONLY:
            readonly.append(name)
    if unknown:
        all_names = [str(p.Name) for p in info.getProperties()]
        hints = []
        for bad in unknown:
            close = close_style_names(bad, all_names)
            if close and close[0] != bad:
                hints.append("'%s' -> '%s'?" % (bad, close[0]))
        hint_text = (" Did you mean: %s" % ", ".join(hints)) if hints else ""
        return make_tool_error(
            "Unknown property: %s.%s" % (", ".join(unknown), hint_text),
            code="UNKNOWN_PROPERTY",
        )
    if readonly:
        return make_tool_error(
            "Read-only property cannot be modified: %s." % ", ".join(readonly),
            code="READ_ONLY_PROPERTY",
        )
    return None


class _DirectFormatReport(NamedTuple):
    """Per-cursor result of StyleFormatText: cleared names, whether any ParagraphFormat redline
    was recorded, whether every recordable touched paragraph in this cursor was recorded (the
    caller requires at least one cursor to record a paragraph so empty cells do not clear
    ``para_complete``), and any direct paragraph property names that Reject will drop.
    """

    cleared: list[str]
    para_recorded: bool
    para_complete: bool
    unrestorable: frozenset[str]


# Paragraph properties whose change Reject undoes. Reject keeps a direct page break, page
# style, or writing direction (lcl_RstAttr in docfmt.cxx), so those changes stay untracked.
_RECORDABLE_PARA_PROPERTIES = frozenset({*REVERT_PARA_PROPERTIES, "NumberingStyleName"} - {"BreakType", "WritingMode"})
# SwUnoCursorHelper::SetCursorPropertyValue (sw/source/core/unocore/unoobj.cxx) writes these straight
# to the text node (SwTextNode::SetAttrListLevel, SetCountedInList) without an undo action, so
# commit_or_rollback's undo group holds nothing that restores them. ParaIsNumberingRestart is not
# listed: it goes through SwDoc::SetNumRuleStart (sw/source/core/doc/docnum.cxx), which appends
# SwUndoNumRuleStart, so the tool's single undo step restores it.
_NOT_UNDOABLE_PARA_PROPERTIES = frozenset({"NumberingLevel", "NumberingIsNumber"})


def _records_char_format(doc: Any, cursors: list[Any]) -> bool:
    """True when a character write on *cursors* is recorded: Writer is recording and there is text
    to record a Format redline on, which a caret does not have."""
    return is_recording_changes(doc) and not all(c.isCollapsed() for c in cursors)


def _has_hyperlink(cursor: Any) -> bool:
    """True when some text in *cursor*'s range already carries a hyperlink.

    A Format redline does not save the old link (lcl_SetRedline clears RES_TXTATR_INETFMT,
    DocumentContentOperationsManager.cxx) and Reject resets the range's attributes, so a
    recorded change of an existing link's target removes the link on Reject.
    """
    for para in iter_elements(cursor.createEnumeration()):
        if not para.supportsService("com.sun.star.text.Paragraph"):
            continue
        for portion in iter_elements_limited(para.createEnumeration(), CAPTURE_PORTION_LIMIT):
            if portion.getPropertyValue("HyperLinkURL"):
                return True
    return False


# Writer rejects setting these to their own default, so a reset of them cannot be recorded.
_UNRECORDABLE_CHAR_RESETS = frozenset({"CharAutoStyleName", "CharInteropGrabBag"})


def _recordable_reset_values(cursor: Any, names: Iterable[str]) -> dict[str, Any]:
    """Values to set before a reset so Track Changes records it.

    SwDoc::ResetAttrs (docfmt.cxx) records nothing. lcl_SetRedline
    (DocumentContentOperationsManager.cxx) stores each portion's old character
    attributes when a value is set. The value itself is irrelevant because the
    reset drops it.
    """
    values: dict[str, Any] = {}
    for name in names:
        if name == "CharStyleName":
            # CharStyleName's property default is "", which SwUnoCursorHelper::SetCharStyle rejects.
            values[name] = ROOT_CHAR_STYLE
        elif name.startswith("Char") and name not in _UNRECORDABLE_CHAR_RESETS:
            default = cursor.getPropertyDefault(name)
            if default is not None:  # void for property-map entries without a pool item
                values[name] = default
    return values


def _crosses_deletion_error(mode: search_normalize.MatchMode | None) -> dict[str, Any]:
    msg = (
        replace_refusals.SELECTION_CROSSES_DELETION_MESSAGE
        if mode is None
        else replace_refusals.CROSSES_DELETION_MESSAGE
    )
    err = make_tool_error(
        msg,
        code="MATCH_CROSSES_DELETION",
        top_level={"applied": False, "matched": True},
    )
    if mode is not None:
        err.update(mode.result_fields())
    return err


_FULLY_STRUCK_MESSAGE = (
    "All of the document's text is in pending tracked deletions, so nothing was formatted. "
    "Do not accept or reject those deletions."
)


def _locked_error(lock: EditLock, mode: search_normalize.MatchMode | None) -> dict[str, Any]:
    """Refusal shape for a locked style target; keeps ``applied``/``matched`` and the search mode fields like ``_crosses_deletion_error``."""
    err = make_tool_error(
        lock.message,
        code=lock.code,
        top_level={"applied": False, "matched": True},
    )
    if mode is not None:
        err.update(mode.result_fields())
    return err


def target_cursors(
    ctx: ToolContext,
    kwargs: dict[str, Any],
    *,
    check_crossing: bool = True,
) -> tuple[list[Any], dict[str, Any] | None, search_normalize.MatchMode | None, int, list[EditLock]]:
    """Resolve target kwargs into (cursors, error_payload, search_mode, skipped_crossing, locks)."""
    target = kwargs.get("target", "selection")
    if target != "search":
        try:
            cursor = resolve_target_cursor(
                ctx,
                target,
                kwargs.get("old_content"),
                case_sensitive=kwargs.get("case_sensitive"),
            )
            # full_document is exempted because contracts commonly begin or end with a protected TOC.
            if target != "full_document" and (lock := edit_lock(ctx.doc, cursor)) is not None:
                return [], _locked_error(lock, None), None, 0, []
            if (
                target == "selection"
                and check_crossing
                and not cursor.isCollapsed()
                and edit_is_recorded(ctx.doc)
                and TrackedDeletions(ctx.doc).overlaps(cursor)
            ):
                return [], _crosses_deletion_error(None), None, 0, []
            cursors = [cursor]
            if target == "full_document":
                # The last one spans the body, which cursors[0] already does.
                cursors += list(covering_cursors(ctx.doc.getText()))[:-1]
                if check_crossing and edit_is_recorded(ctx.doc):
                    # A recorded character format over a foreign Delete stacks on it
                    # (PreAppendFormatRedline -> PreAppendForeignRedline, DocumentRedlineManager.cxx),
                    # and Accept All then keeps the struck text; leaving struck text out keeps
                    # Reject restoring it in its old formatting.
                    deletions = TrackedDeletions(ctx.doc)
                    if deletions:
                        cursors = [live for c in cursors for live in _live_cursors(c, deletions)]
                        if not cursors:
                            return [], make_tool_error(
                                _FULLY_STRUCK_MESSAGE,
                                code="MATCH_CROSSES_DELETION",
                                top_level={"applied": False, "matched": True},
                            ), None, 0, []
            return cursors, None, None, 0, []
        except ValueError as ve:
            return [], make_tool_error(str(ve), code="INVALID_PARAM"), None, 0, []

    # target='search' resolves its own ranges here so a miss returns the structured
    # build_search_not_found_response payload; resolve_target_cursor serves other targets
    # and raises ValueError. Each match gets a cursor in its own text object (cell/frame safe).
    s = search_normalize.prepare_old_content(kwargs.get("old_content"))
    if not s:
        return [], make_tool_error(
            "target='search' requires old_content.",
            code="INVALID_PARAM",
            top_level={"applied": False, "matched": False},
        ), None, 0, []
    cs = search_options.explicit_case_sensitive(kwargs.get("case_sensitive"))
    occ = kwargs.get("occurrence")
    many = bool(kwargs.get("all_matches")) or occ is not None
    ranges, mode = search_find.find_replaceable_ranges(
        ctx.doc,
        s,
        False,
        cs,
        limit=search_options.MAX_SEARCH_REPLACEMENTS if many else 1,
    )
    if not ranges:
        res = search_miss.build_search_not_found_response(
            ctx.doc, s, case_sensitive=mode.case_sensitive, all_matches=many, refuse_oversized=True
        )
        # build_search_not_found_response takes no top_level kwarg, so its payload is extended here.
        res.update({"target": "search", "applied": False, "matched": False})
        res.update(mode.result_fields())
        return [], res, mode, 0, []
    if occ is not None:
        # Schema type integer (bool fails). validate has no min/max.
        if occ < 0 or occ >= len(ranges):
            err = make_tool_error(
                "occurrence %s out of range (found %d match(es), use 0..%d)."
                % (occ, len(ranges), len(ranges) - 1),
                code="OCCURRENCE_OUT_OF_RANGE",
            )
            err.update(mode.result_fields())
            return [], err, mode, 0, []
        ranges = [ranges[occ]]
    skipped = 0
    if check_crossing and edit_is_recorded(ctx.doc):
        # A recorded character format over a pending Delete (whether target="search" or
        # target="selection") becomes a Format redline, and the struck text is live again.
        deletions = TrackedDeletions(ctx.doc)
        before = len(ranges)
        ranges = [r for r in ranges if not deletions.overlaps(r)]
        skipped = before - len(ranges)
        if not ranges:
            return [], _crosses_deletion_error(mode), mode, 0, []
    editable: list[Any] = []
    locks: list[EditLock] = []
    for r in ranges:
        if (lock := edit_lock(ctx.doc, r)) is not None:
            locks.append(lock)
        else:
            editable.append(r)
    if not editable:
        return [], _locked_error(locks[0], mode), mode, 0, []
    return [cursor_spanning_range(r) for r in editable], None, mode, skipped, locks


def _live_cursors(scope: Any, deletions: TrackedDeletions) -> list[Any]:
    """Cursors covering the text of *scope* that no pending deletion strikes.

    A recorded character format over a foreign Delete stacks on it
    (``PreAppendFormatRedline`` -> ``PreAppendForeignRedline``,
    ``DocumentRedlineManager.cxx``), and Accept All then keeps the struck text.
    Collapsed cursors spanning a lone empty paragraph are kept so paragraph
    properties still reach it.
    """
    if not deletions.overlaps(scope):
        return [scope]
    text = scope.getText()
    cursors: list[Any] = []
    run: list[Any] = []

    def flush(items: list[Any]) -> None:
        if not items:
            return
        cursor = text.createTextCursorByRange(items[0].getStart())
        cursor.gotoRange(items[-1].getEnd(), True)
        items.clear()
        if not cursor.isCollapsed() or (cursor.isStartOfParagraph() and cursor.isEndOfParagraph()):
            cursors.append(cursor)

    for el in iter_elements(scope.createEnumeration()):
        if is_text_table(el):
            flush(run)
            if deletions.state_at(el).in_delete:
                continue
            # Set properties on cursors inside each cell, never the cell XText itself:
            # setting properties on an SwXCell sets cell properties, not character properties.
            for name in el.getCellNames():
                for c in covering_cursors(el.getCellByName(name)):
                    cursors.extend(_live_cursors(c, deletions))
        elif not deletions.overlaps(el):
            run.append(el)
        else:
            flush(run)
            state = deletions.state_at(el)
            gap: list[Any] = []
            for portion, _chunk in visible_portions(el, state=state):
                if state.saw_delete:
                    state.saw_delete = False
                    flush(gap)
                gap.append(portion)
            flush(gap)
    flush(run)
    return cursors


def apply_to_cursors(
    ctx: ToolContext,
    session: EditReviewSession,
    cursors: list[Any],
    apply_one: Callable[[Any], Any],
    label: str,
) -> tuple[list[Any], dict[str, Any] | None]:
    """Apply *apply_one* across *cursors* as one undo step and one reviewable change of *session*.

    The undo group is outermost, so a failure on any cursor rolls back every write and drops the
    change record; ``record_mutation``'s group nests and leaves the rollback to it. With undo
    unavailable nothing is written, because an unrecorded write would make Ctrl+Z revert the
    user's previous edit (``SfxUndoManager::ImplAddUndoAction_NoNotify``,
    ``svl/source/undo/undo.cxx``).
    """
    reports: list[Any] = []

    def mutate() -> None:
        for c in cursors:
            reports.append(apply_one(c))

    err = commit_or_rollback_mutation(
        ctx.doc,
        next_agent_edit_undo_title(),
        lambda: session.record_mutation(mutate),
        label,
        f"Failed to apply {label}; the change was rolled back",
        session=session,
    )
    return ([], err) if err is not None else (reports, None)


def _with_normalized_old_content(kwargs: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    if kwargs.get("target") == "search":
        result.setdefault("normalized_old_content", search_normalize.prepare_old_content(kwargs.get("old_content")))
    return result


_SEARCH_MATCH_PROPERTIES: dict[str, Any] = {
    "case_sensitive": {"type": "boolean", "description": f"For target='search': {search_options.LADDER_CASE_SENSITIVE_DESCRIPTION}"},
    "all_matches": {"type": "boolean", "default": False, "description": "For target='search': apply to EVERY occurrence of old_content (false = first only)."},
    "occurrence": {"type": "integer", "description": "For target='search': apply to this single 0-based occurrence instead of the first."},
}


class ApplyStyle(ToolBase):
    """Apply a paragraph or character style."""

    name: str | None = "apply_style"
    description: str = (
        "Apply a style to a target. Use family='ParagraphStyles' for paragraph "
        "styles (e.g. Heading 1) or family='CharacterStyles' for character "
        "styles (e.g. Source Text). Use 'No Character Style' "
        "with family='CharacterStyles' to remove a character style (hand-set formatting stays). "
        "Use target='selection' (default), 'beginning', 'end', 'full_document', "
        "or 'search' with old_content. "
        "Re-applying a style does not keep a quote indent — LibreOffice drops direct Para*."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "description": "Style name (e.g. Heading 1, Source Text)."},
            "family": enum_param(TEXT_STYLE_FAMILIES, "Style family.", default="ParagraphStyles"),
            "target": enum_param(INSERT_TARGETS, "Where to apply the style."),
            "old_content": {"type": "string", "description": "Text to find and apply style to if target = 'search'."},
            **_SEARCH_MATCH_PROPERTIES,
            "clear_direct": {"type": "string", "enum": ["none", "style_props", "all"], "default": "style_props", "description": (
                "Direct (hand-set) formatting on the target, ParagraphStyles only. "
                "'none' keeps hand-set character formatting (font, size, emphasis); a style change still resets direct paragraph indents and alignment. "
                "'style_props' drops direct font, size, paragraph indents/spacing and alignment so the style shows; bold, italic and colour stay. "
                "'all' drops every direct override, like Ctrl+M; refused with target='full_document'. "
                "To drop hand-set formatting without changing the style, use style_format_text reset.")},
        },
        "required": ["style"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def _apply_one(
        self,
        ctx: ToolContext,
        family: str,
        uno_value: str,
        cursor: Any,
        clear_direct: Literal["none", "style_props", "all"] = "style_props",
        *,
        author: str | None = None,
    ) -> ParagraphStyleApplyReport | None:
        """Apply the style to one cursor. Returns the direct-formatting report (or None)."""
        if family == "ParagraphStyles":
            return apply_paragraph_style_preserving_direct_char(
                ctx.doc, cursor, uno_value, clear_direct, author=author
            )
        cursor.setPropertyValue("CharStyleName", uno_value)
        return None

    @staticmethod
    def _merge_reports(reports: list[Any]) -> dict[str, Any]:
        """Fold per-range reports into the fields echoed on the tool result."""
        out: dict[str, Any] = {}
        for rep in reports:
            if not rep:
                continue
            # One value per property across all ranges (last one wins). This is a signal that
            # direct formatting was in play, not a per-range ledger.
            for key in ("preserved_char_overrides", "removed_char_overrides"):
                if rep.get(key):
                    out.setdefault(key, {}).update(rep[key])
            for key in ("cleared_char_properties", "cleared_paragraph_properties"):
                if rep.get(key):
                    out[key] = rep[key]  # same list for every range; last one wins
            if rep.get("warning"):
                # Keep distinct warnings across ranges without repeating identical ones.
                existing = out.get("warning")
                if not existing:
                    out["warning"] = rep["warning"]
                elif rep["warning"] not in existing:
                    out["warning"] = f"{existing} {rep['warning']}"
            if rep.get("capture_incomplete"):
                out["capture_incomplete"] = True
            if "tracked" in rep:
                out["tracked"] = out.get("tracked", False) or rep["tracked"]
            if rep.get("style_unreviewed"):
                out["style_unreviewed"] = True
        return out

    @staticmethod
    def _resolve_clear_direct(family: str, raw: str) -> str:
        """Paragraph styles default to style_props so the house font shows without a retry.

        Character styles ignore direct-clear flags; schema-default 'style_props'
        treats as 'none'. Explicit 'all' is preserved so execute can reject it.
        """
        return "none" if family == "CharacterStyles" and raw == "style_props" else raw

    def _style_not_found(
        self,
        ctx: ToolContext,
        style_name: str,
        family: str,
        uno_value: str,
        kwargs: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Resolve the style name before any document write so near-miss names return a guided
        tool error with case-insensitive suggestions instead of an opaque UNO
        IllegalArgumentException.
        """
        fam = uno_read(lambda: ctx.doc.getStyleFamilies().getByName(family), None)
        if fam is None or uno_read(lambda: fam.hasByName(uno_value), True):
            return None  # can't enumerate styles (exotic doc): let the apply path report
        args = dict(kwargs)
        old_c = args.get("old_content")
        replay = None if isinstance(old_c, str) and len(old_c) > 100 else args  # no truncated needle
        return missing_style_error(self, style_name, family, fam, replay=replay)

    def _success(
        self,
        style_name: str,
        family: str,
        target: str,
        reports: list[ParagraphStyleApplyReport | None],
        *,
        char_tracked: bool,
    ) -> dict[str, Any]:
        res: dict[str, Any] = {
            "status": "ok",
            "style_name": style_name,
            "family": family,
            "target": target,
            "applied": True,
        }
        if target == "search":
            res.update({"matched": True, "applied_count": len(reports)})
            res["message"] = "Applied style '%s' (%s) to %d match(es)." % (style_name, family, len(reports))
        else:
            res["message"] = "Applied style '%s' (%s) to %s." % (style_name, family, target)
        res.update(self._merge_reports(reports))
        if char_tracked or res.get("tracked"):
            flag_tracked(res)
            return res
        if "tracked" not in res:
            flag_style_unreviewed(res)
        return res

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _with_normalized_old_content(kwargs, self._execute(ctx, **kwargs))

    def _execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = kwargs["style"].strip()
        if not style_name:
            return self._tool_error("style is required.", code="INVALID_PARAM")

        family = kwargs.get("family", "ParagraphStyles")
        target = kwargs.get("target", "selection")

        # The clear token writes the root style; see ROOT_CHAR_STYLE.
        uno_value = ROOT_CHAR_STYLE if (family == "CharacterStyles" and style_name == NO_CHAR_STYLE_NAME) else style_name

        miss = self._style_not_found(ctx, style_name, family, uno_value, kwargs)
        if miss is not None:
            return miss

        clear_direct = cast("Literal['none', 'style_props', 'all']", self._resolve_clear_direct(family, kwargs.get("clear_direct", "style_props")))
        if clear_direct != "none":
            if family != "ParagraphStyles":
                return self._tool_error(
                    "clear_direct only applies to family='ParagraphStyles'. "
                    "Use style_format_text reset to drop hand-set character formatting.",
                    code="INVALID_PARAM",
                )
            if clear_direct == "all" and target == "full_document":
                # Ctrl+M on the whole document wipes emphasis as well as fonts — force the
                # per-range path. style_props (the default) is allowed: house font/size win
                # and bold/italic/colour stay.
                return self._tool_error(
                    "clear_direct='all' is not allowed with target='full_document': it would "
                    "flatten emphasis across the whole document. Style each range separately "
                    "(target='search') instead, or omit clear_direct to use style_props.",
                    code="INVALID_PARAM")

        # Paragraph/page styles turn recording off during the write and record only a ParagraphFormat redline,
        # so they cannot turn a Delete redline into a Format redline.
        cursors, err, search_mode, skipped, locks = target_cursors(
            ctx, kwargs, check_crossing=(family == "CharacterStyles")
        )
        if err is not None:
            return err

        def write(session: EditReviewSession) -> tuple[list[Any], dict[str, Any] | None, bool, bool]:
            # makeRedline records the paragraph change itself, so the redline author is passed
            # whenever the edit is recorded.
            author = (
                paragraph_redline_author(ctx.ctx)
                if family == "ParagraphStyles" and edit_is_recorded(ctx.doc, review=session.enabled)
                else None
            )
            char_tracked = family == "CharacterStyles" and _records_char_format(ctx.doc, cursors)
            foreign = char_tracked and format_overlaps_foreign_insertion(ctx.doc, ctx.ctx, cursors)
            reports, err = apply_to_cursors(
                ctx,
                session,
                cursors,
                lambda c: self._apply_one(ctx, family, uno_value, c, clear_direct, author=author),
                "style '%s'" % style_name,
            )
            return reports, err, char_tracked, foreign

        (reports, err, char_tracked, foreign), _recording = run_in_review_session(
            ctx.doc, ctx.ctx, write, format_ranges=cursors
        )
        if err is not None:
            return err

        res = self._success(style_name, family, target, reports, char_tracked=char_tracked)
        replace_refusals.append_skipped_crossing_note(res, skipped)
        append_locked_matches_note(res, locks)
        if res.get("tracked"):
            flag_stacked_format_redlines(res, ctx.doc, cursors)
        if foreign:
            flag_foreign_insertion(res, ctx.doc)
        if search_mode is not None:
            res.update(search_mode.result_fields())
        return res


class StyleFormatText(ToolWriterStyleBase):
    """Set or reset direct formatting properties on text without touching other attributes."""

    name: str | None = "style_format_text"
    description: str = (
        "Set or reset direct formatting on text, keeping everything else. "
        "properties uses UNO names and the same value forms as style_update: "
        "CharWeight (150 bold, 100 normal), CharHeight (points), CharPosture (2 italic), "
        "CharFontName/CharFontNameAsian/CharFontNameComplex, CharColor/CharBackColor (hex), "
        "ParaAdjust (left/center/right/justify), ParaLineSpacing object, Para*Margin (1/100 mm); "
        "any property of a Writer text range is accepted. "
        "reset lists names whose hand-set value is dropped so the style shows. "
        "Paragraph-level properties (Para*, NumberingStyleName, PageDescName, BreakType) change every paragraph the target touches. "
        "target='full_document' covers body text and tables (not headers, footers, frames or footnotes)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "properties": {
                "type": "object",
                "description": "UNO property name to value to set as direct formatting.",
            },
            "reset": {
                "type": "array",
                "items": {"type": "string"},
                "description": "UNO property names whose direct formatting is removed so the style shows.",
            },
            "target": enum_param(["selection", "full_document", "search"], "Text to change.", default="selection"),
            "old_content": {"type": "string", "description": "Text to find and change if target = 'search'."},
            **_SEARCH_MATCH_PROPERTIES,
        },
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _with_normalized_old_content(kwargs, self._execute(ctx, **kwargs))

    def _execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        raw_props = kwargs.get("properties") or {}
        raw_reset = kwargs.get("reset") or []

        reset_names: list[str] = []
        seen_reset: set[str] = set()
        for item in raw_reset:
            if not isinstance(item, str) or not item.strip():
                return self._tool_error("reset entries must be non-empty property names.", code="INVALID_PARAM")
            name = item.strip()
            if name not in seen_reset:
                seen_reset.add(name)
                reset_names.append(name)

        if not raw_props and not reset_names:
            return self._tool_error("Specify at least one property in properties or reset.", code="INVALID_PARAM")

        overlap = [name for name in raw_props if name in seen_reset]
        if overlap:
            return self._tool_error(
                "Cannot both set and reset the same property: %s." % ", ".join(overlap),
                code="INVALID_PARAM",
            )

        try:
            updates = convert_direct_properties(raw_props)
        except ValueError as exc:
            return self._tool_error(str(exc), code="INVALID_PARAM")

        target = kwargs["target"]
        cursors, err, search_mode, skipped, locks = target_cursors(ctx, kwargs)
        if err is not None:
            return err
        if target == "selection" and cursors[0].isCollapsed():
            return self._tool_error(
                "Selection is empty (caret only): select text first, or use target='search'/set_selection.",
                code="INVALID_PARAM",
            )

        all_names = list(updates) + reset_names
        prop_err = _unsupported_property_error(cursors[0].getPropertySetInfo(), all_names)
        if prop_err is not None:
            return prop_err

        reset_values = _recordable_reset_values(cursors[0], reset_names)
        char_tracked = False
        para_author: str | None = None

        # Each cursor covers every table inside its range (nested ones too) because lcl_InsAttr
        # and ResetAttrs walk every node; tables the document starts with have cursors of their own.
        def apply_one(cursor: Any) -> _DirectFormatReport:
            states, incomplete = (
                paragraph_revert_states(expand_to_full_paragraphs(cursor))
                if para_author is not None
                else ([], False)
            )
            pre_updates = {
                k: v
                for k, v in ({**reset_values, **updates} if char_tracked else updates).items()
                if k != "ParaBackColor"
            }
            # style_format_text accepts any cursor property, so an explicit CharColorTheme
            # must win. Fold CharColorTheme = -1 into the same setPropertyValues batch so
            # both PutValue calls share one SvxColorItem: a second call on a >=1000-node
            # range hits SwUnoCursorHelper::GetCursorAttr's ClearItem cutoff
            # (sw/source/core/unocore/unoobj2.cxx:310-324) and overwrites CharColor with black.
            if "CharColor" in updates and "CharColorTheme" not in updates:
                pre_updates["CharColorTheme"] = -1
            set_cursor_properties(cursor, pre_updates)
            if "ParaBackColor" in updates:
                for para in touched_paragraphs(cursor):
                    set_paragraph_background(para, updates["ParaBackColor"])
            cleared = reset_properties_to_default(cursor, reset_names)
            # SwXTextCursor::setPropertiesToDefault (sw/source/core/unocore/unoobj.cxx)
            # silently skips properties outside RES_FRMATR_END (except NumberingStartValue),
            # such as ParaStyleName or ListId; those remain DIRECT_VALUE on the cursor.
            actually_cleared: list[str] = []
            for name in cleared:
                try:
                    state = cursor.getPropertyState(name)
                    if state.value == "DIRECT_VALUE":
                        continue
                except Exception as exc:
                    reraise_if_disposed(exc)
                actually_cleared.append(name)
            if para_author is None:
                return _DirectFormatReport(actually_cleared, False, False, frozenset())
            # After the character write: Reject All works backwards, and rejecting a Format redline
            # over a whole paragraph also drops the paragraph's direct formatting (SwDoc::ResetAttrs),
            # so the ParagraphFormat redline must be rejected last. Rejecting it on a list item or a
            # heading resets the list level (DelNumRules in lcl_RejectRedline), so those paragraphs
            # get none: a direct property the user cannot reject costs less than a clause that loses
            # its number. apply_style records them anyway, because there the redline is the only
            # way to reject the style.
            recordable = [s for s in states if s.recorded or not s.numbered]
            recorded, failed, unrestorable = record_paragraph_formats(recordable, para_author)
            complete = not failed and not incomplete and len(recordable) == len(states)
            return _DirectFormatReport(actually_cleared, recorded > 0, complete, frozenset(unrestorable))

        def write(session: EditReviewSession) -> tuple[list[Any], dict[str, Any] | None, bool, bool, bool]:
            nonlocal char_tracked, para_author
            recording = is_recording_changes(ctx.doc)
            char_tracked = _records_char_format(ctx.doc, cursors) and bool(
                reset_values or any(is_text_property(n) for n in updates)
            )
            if recording and any(n in _RECORDABLE_PARA_PROPERTIES for n in all_names):
                para_author = paragraph_redline_author(ctx.ctx)
            relinked = (
                char_tracked
                and any(n.startswith("HyperLink") for n in all_names)
                and any(_has_hyperlink(c) for c in cursors)
            )
            foreign = char_tracked and format_overlaps_foreign_insertion(ctx.doc, ctx.ctx, cursors)
            reports, err = apply_to_cursors(ctx, session, cursors, apply_one, "direct formatting")
            return reports, err, recording, relinked, foreign

        (reports, err, recording, relinked, foreign), _recording = run_in_review_session(
            ctx.doc, ctx.ctx, write, format_ranges=cursors
        )
        if err is not None:
            return err

        tracked = char_tracked or any(r.para_recorded for r in reports)
        para_complete = any(r.para_recorded for r in reports) and all(r.para_complete for r in reports)
        unrestorable = frozenset().union(*(r.unrestorable for r in reports))
        cleared_set = {name for rep in reports for name in rep.cleared}
        reset_done = [name for name in reset_names if name in cleared_set]
        not_reset = [name for name in reset_names if name not in cleared_set]

        applied_props = {name: schema_prop_value(name, val) for name, val in updates.items()}
        after: dict[str, Any] = {}
        for name in all_names:
            try:
                if name == "ParaBackColor":
                    # The cursor reads its own RES_BACKGROUND, not the paragraph fill.
                    raw_after = next(touched_paragraphs(cursors[0])).getPropertyValue(name)
                else:
                    raw_after = cursors[0].getPropertyValue(name)
                after[name] = schema_prop_value(name, raw_after) if raw_after is not None else None
            except Exception as exc:
                reraise_if_disposed(exc)
                after[name] = None

        res: dict[str, Any] = {
            "status": "ok",
            "target": target,
            "applied": bool(applied_props or reset_done),
            "properties": applied_props,
            "reset": reset_done,
            "after": after,
            "tracked": tracked,
        }
        if not_reset:
            res["not_reset"] = not_reset
        if target == "search":
            res.update({"matched": True, "applied_count": len(reports)})
            scope_desc = "%d match(es)" % len(reports)
        else:
            scope_desc = target

        parts = []
        if applied_props:
            parts.append("set %s" % ", ".join(applied_props.keys()))
        if reset_done:
            parts.append("reset %s" % ", ".join(reset_done))
        if parts:
            res["message"] = "Applied direct formatting (%s) on %s." % ("; ".join(parts), scope_desc)
        else:
            res["message"] = "No direct formatting was changed on %s (could not reset: %s)." % (
                scope_desc, ", ".join(not_reset)
            )
        replace_refusals.append_skipped_crossing_note(res, skipped)
        append_locked_matches_note(res, locks)

        warnings: list[str] = []
        for font_prop in FONT_NAME_PROPERTIES:
            if font_prop in updates:
                w = font_not_installed_warning(ctx, updates[font_prop])
                if w:
                    warnings.append(w)

        def is_untracked(name: str) -> bool:
            if name in _RECORDABLE_PARA_PROPERTIES:
                return not para_complete
            if relinked and name.startswith("HyperLink"):
                return True
            if name in reset_names:
                return not char_tracked or name not in reset_values
            return not char_tracked or not is_text_property(name)

        untracked = [n for n in (*updates, *reset_done) if is_untracked(n)]
        if recording and untracked:
            warnings.append(
                "Not fully recorded as a tracked change (carets, headings, list items and empty paragraphs "
                "are not recorded, nor are page breaks, page styles, writing direction, list levels and "
                "changes to an existing hyperlink, whose Reject removes the link): %s."
                % ", ".join(untracked)
            )
        if unrestorable:
            warnings.append(unrestorable_note(unrestorable))
        not_undoable = [n for n in updates if n in _NOT_UNDOABLE_PARA_PROPERTIES]
        if not_undoable:
            warnings.append(
                "Ctrl+Z cannot undo %s; tell the user to change it back by hand if needed." % ", ".join(not_undoable)
            )
        if not_reset:
            warnings.append(
                "Could not reset as direct formatting: %s." % ", ".join(not_reset)
            )
        if warnings:
            res["warning"] = " ".join(warnings)

        if tracked:
            flag_tracked(res)
            flag_stacked_format_redlines(res, ctx.doc, cursors)
        if untracked or not tracked or unrestorable:
            flag_style_unreviewed(res, ctx.doc)
        if foreign:
            flag_foreign_insertion(res, ctx.doc)
        if search_mode is not None:
            res.update(search_mode.result_fields())
        return res
