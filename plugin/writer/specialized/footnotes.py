# WriterAgent - AI Writing Assistant for LibreOffice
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
"""Specialized tools for managing Footnotes and Endnotes in Writer."""

from __future__ import annotations

from functools import partial
from typing import Any

from plugin.doc.compound_undo import (
    RollbackFailedError,
    UndoContextLeakError,
    UndoStepOrRollback,
    add_undo_action,
)
from plugin.doc.text_helpers import (
    TrackedDeletions,
    get_string_without_tracked_deletions,
    normalize_linebreaks,
)
from plugin.writer import write_report
from plugin.writer.specialized_base import (
    ToolWriterFootnoteBase,
    enum_param,
    index_error,
)
from plugin.framework.errors import (
    ToolExecutionError,
    make_tool_error,
    reraise_if_disposed,
    resolve_exception_message,
)
from plugin.framework.i18n import _
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.recorded_edit import (
    flag_tracked,
    flag_tracked_delete,
    flag_unrejectable_style,
    flag_untracked,
    record_write,
    review_recording_enabled,
    run_in_undo_group,
)
from plugin.writer.edit_locks import (
    clear_note_number_style_on_words,
    plain_text_blockers,
    refuse_form_field_in_ranges,
)
from plugin.writer.surgical_replace import record_preserve_replace
from plugin.writer.record_changes import is_recording_changes
from plugin.writer.replace_refusals import (
    OWN_FORMAT_CHANGE_WARNING,
    FormatChangeGuard,
    unrecorded_replace_refusals,
)
from plugin.writer.search_find import occurrence_range_or_error
from plugin.writer.search_options import LADDER_CASE_SENSITIVE_DESCRIPTION, explicit_case_sensitive
from plugin.writer.styles import NO_CHAR_STYLE_NAME, ROOT_CHAR_STYLE, missing_style_error
from plugin.writer.target_resolver import require_selection_range


NOTE_TYPES: list[str] = ["footnote", "endnote"]

_NOTE_METHODS: dict[tuple[str, str], str] = {
    ("footnote", "notes"): "getFootnotes",
    ("endnote", "notes"): "getEndnotes",
    ("footnote", "settings"): "getFootnoteSettings",
    ("endnote", "settings"): "getEndnoteSettings",
}


def _note_api(doc: Any, note_type: str, kind: str) -> Any:
    return getattr(doc, _NOTE_METHODS[note_type, kind])()


def _note_at_index(doc: Any, note_type: str, index: int) -> tuple[Any, Any, dict[str, Any] | None]:
    notes = _note_api(doc, note_type, "notes")
    count = notes.getCount()
    err = index_error(index, count, note_type)
    if err:
        return None, None, make_tool_error(err)
    return notes, notes.getByIndex(index), None


class FootnotesInsert(ToolWriterFootnoteBase):
    name: str | None = "footnote_insert"
    description: str = (
        "Inserts a new footnote or endnote. Without insert_after, uses the current view cursor. "
        "When the insert position must be specific (e.g. delegated sub-agent work), pass insert_after: "
        "document text to find; the footnote anchor is inserted immediately after the first occurrence "
        "(or after the occurrence-th match when occurrence is set). Match the document verbatim. "
        "Note text appears at the foot of the page (footnote) or end of document (endnote). "
        "Optional custom label/mark; otherwise auto-numbered."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "note": enum_param(NOTE_TYPES, "Whether to insert a footnote or an endnote."),
            "text": {"type": "string", "description": "The content of the footnote or endnote."},
            "label": {"type": "string", "description": "Optional custom mark (e.g., '*'). If omitted or empty, it uses auto-numbering."},
            "insert_after": {
                "type": "string",
                "description": (
                    "If non-empty, find this substring in the document and insert the footnote/endnote "
                    "anchor immediately after that match instead of using the view cursor. "
                    "Use the exact text from the document (or from the delegating task). Required when "
                    "position matters and the tool is run outside normal user cursor control."
                ),
            },
            "occurrence": {"type": "integer", "default": 0, "description": ("0-based index when insert_after matches multiple times (0 = first match).")},
            "case_sensitive": {"type": "boolean", "description": LADDER_CASE_SENSITIVE_DESCRIPTION},
        },
        "required": ["note", "text"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        note_type = kwargs["note"]
        # Writer's setString writes a raw \r\n as two breaks: a new paragraph, then a line break.
        text = normalize_linebreaks(kwargs["text"])
        label = kwargs.get("label", "")

        insert_after = kwargs.get("insert_after") or ""
        has_search = bool(insert_after.strip())
        case_sensitive = explicit_case_sensitive(kwargs.get("case_sensitive"))
        doc = ctx.doc

        mode = None
        if has_search:
            rng, err, mode = occurrence_range_or_error(
                doc, insert_after, kwargs["occurrence"], case_sensitive=case_sensitive, subject="insert_after"
            )
            if err is not None:
                err.update(mode.result_fields())
                return err
            assert rng is not None
        else:
            rng = require_selection_range(ctx)

        t_cursor = rng.getText().createTextCursorByRange(rng)
        t_cursor.collapseToEnd()

        service_name = "com.sun.star.text.Footnote" if note_type == "footnote" else "com.sun.star.text.Endnote"
        note = doc.createInstance(service_name)
        if not note:
            return self._tool_error(f"Failed to create a {note_type}.")

        if label:
            note.setLabel(label)

        def _attach() -> None:
            t_cursor.getText().insertTextContent(t_cursor, note, False)
            note.setString(text)

        _unused, recording = record_write(doc, ctx.ctx, _attach)

        res: dict[str, Any] = {"status": "ok", "message": f"Successfully inserted {note_type}.", "label": note.getLabel()}
        if mode is not None:
            mode.apply_result_fields(res)
        if recording:
            flag_tracked(res)
        return res


def _note_text(deletions: TrackedDeletions, note: Any) -> str:
    """Visible text of *note* with checkbox glyphs and drop-down entries shown, hiding pending deletions.

    Not ``text_of``: its ``getString()`` fast path drops form-field glyphs (``OutASC_SwTextNode``);
    ``footnote_edit`` compares against this same text, and ``table_get_cells._cell_text`` reads cells
    the same way.
    """
    return normalize_linebreaks(get_string_without_tracked_deletions(note, deletions.state_at(note)))


class FootnotesList(ToolWriterFootnoteBase):
    name: str | None = "footnote_list"
    description: str = "Lists all existing footnotes or endnotes in the document, including their indices, labels (if custom), and text content. Use this index for editing or deleting. pending_deletion=true marks a note whose mark is inside a pending tracked deletion."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"note": enum_param(NOTE_TYPES, "Whether to list footnotes or endnotes.")},
        "required": ["note"],
    }
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        note_type = kwargs["note"]
        doc = ctx.doc

        notes = _note_api(doc, note_type, "notes")
        count = notes.getCount()

        deletions = TrackedDeletions(doc)
        results = []
        for i in range(count):
            note = notes.getByIndex(i)
            label = note.getLabel()
            row: dict[str, Any] = {"index": i, "label": label, "text": _note_text(deletions, note)}
            # A note whose mark sits in struck text goes when the deletion is accepted.
            if deletions.overlaps(note.getAnchor()):
                row["pending_deletion"] = True
            results.append(row)

        return {"status": "ok", "count": count, "notes": results}


_NOTE_DELETION_REFUSAL = (
    "The edited words overlap a pending tracked deletion in this note. Keep the words next to the "
    "pending deletion unchanged (exactly as footnote_list shows them) and only the rest is rewritten, "
    "or ask the user to turn Track Changes on so the rewrite is recorded. Do not accept or reject "
    "the deletion yourself."
)
_NOTE_INSERTION_REFUSAL = (
    "The edited words overlap another author's pending tracked insertion in this note, and Track "
    "Changes is off. Keep the words in that insertion unchanged (exactly as footnote_list shows them) "
    "and only the rest is rewritten, or ask the user to turn Track Changes on so the rewrite is "
    "recorded beside it. Do not accept or reject the insertion yourself."
)
_NOTE_FORM_FIELD_REFUSAL = (
    "This rewrite would strike a checkbox or drop-down in the note. Keep the shown glyph or "
    "entry (\u2610, \u2612, or the chosen drop-down entry) and the words on each side of it "
    "unchanged, so only the changed words are rewritten."
)


class FootnotesEdit(ToolWriterFootnoteBase):
    name: str | None = "footnote_edit"
    description: str = (
        "Edits a footnote or endnote. You must provide the index (from footnote_list) "
        "and the new text content. Only the words that differ are replaced, so the rest of the "
        "note keeps its fonts, sizes and italics. Refuses notes with text fields, links or several "
        "paragraphs, and, with Track Changes off, a rewrite of most of a note whose parts are "
        "formatted differently; say so in your answer so the main agent can edit the note text directly. "
        "You can optionally provide a new custom label, or set it to an empty string to revert to "
        "auto-numbering."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "note": enum_param(NOTE_TYPES, "Whether to edit a footnote or an endnote."),
            "index": {"type": "integer", "description": "The 0-based index of the note to edit (from footnote_list)."},
            "text": {"type": "string", "description": "The new text content for the note."},
            "label": {"type": "string", "description": "Optional custom mark (e.g., '*'). Leave empty to revert to auto-numbering."},
        },
        "required": ["note", "index"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        if "text" not in kwargs and "label" not in kwargs:
            return self._tool_error("Provide text and/or label.")
        note_type = kwargs["note"]
        index = kwargs["index"]
        doc = ctx.doc
        _notes, note, err = _note_at_index(doc, note_type, index)
        if err is not None:
            return err

        old_label = note.getLabel() if "label" in kwargs else None
        deletions = TrackedDeletions(doc)
        new_text: str | None = None
        if "text" in kwargs:
            wanted = normalize_linebreaks(kwargs["text"])
            if wanted != _note_text(deletions, note):
                # record_preserve_replace keeps direct fonts and sizes, and keeps checkboxes and
                # drop-downs in place via form_field_gaps (or zero-width matching when left out).
                # With Track Changes off, text written at or over a field refuses with
                # OBJECT_IN_REPLACE_RANGE; while recording, text typed at a field goes in beside it
                # and a rewrite that would strike the field is refused by _before_write. Only
                # content it cannot rewrite in place is refused here.
                blockers = plain_text_blockers(doc, note, include_shown_form_fields=False)
                if blockers:
                    return self._tool_error(
                        "Cannot edit %s at index %d with footnote_edit because it contains more than plain text (%s). "
                        "Report this so the text can be edited directly."
                        % (note_type, index, ", ".join(blockers)),
                        code="RICH_CONTENT_NOT_SUPPORTED",
                    )
                new_text = wanted

        session = EditReviewSession(doc, ctx.ctx, enabled=review_recording_enabled())
        format_guard = FormatChangeGuard(doc)

        def _edit() -> tuple[write_report.FormattingOutcome, bool]:
            recording = is_recording_changes(doc)
            outcome: write_report.FormattingOutcome = write_report.FORMATTING_UNCHANGED
            if new_text is not None:
                def _before_write(ranges: list[Any]) -> None:
                    if not recording:
                        for code in unrecorded_replace_refusals(doc, deletions, ranges):
                            if code is not None:
                                msg = _NOTE_DELETION_REFUSAL if code == "MATCH_CROSSES_DELETION" else _NOTE_INSERTION_REFUSAL
                                raise ToolExecutionError(msg, code=code)
                    else:
                        refuse_form_field_in_ranges(ranges, _NOTE_FORM_FIELD_REFUSAL)
                    format_guard(ranges)

                span = note.createTextCursor()
                span.gotoEnd(True)
                outcome = record_preserve_replace(
                    session, doc, span, new_text, session.enabled, before_write=_before_write
                )
                write_report.raise_if_formatting_remapped(
                    outcome,
                    subject=f"{note_type} at index {index}",
                    tool_name="footnote_edit",
                    keep_hint="Keep the unchanged words exactly as footnote_list shows them so only the changed words are replaced,",
                )
                clear_note_number_style_on_words(doc, note)
            if "label" in kwargs:
                session.record_mutation(lambda: note.setLabel(kwargs["label"]))
            return outcome, recording

        try:
            outcome, recording = run_in_undo_group(doc, session, _edit, what="this note edit")
        except ToolExecutionError as e:
            return self._tool_error(str(e), code=e.code)

        result: dict[str, Any] = {
            "status": "ok",
            "message": f"Successfully edited {note_type} at index {index}.",
        }
        write_report.apply_formatting_outcome(result, outcome)
        if format_guard.own and outcome != write_report.FORMATTING_UNCHANGED:
            flag_unrejectable_style(result, OWN_FORMAT_CHANGE_WARNING)
        if recording and outcome != write_report.FORMATTING_UNCHANGED:
            flag_tracked(result)
        if "label" in kwargs and kwargs["label"] != old_label:
            flag_untracked(
                result,
                doc,
                _(
                    "LibreOffice cannot record changing a note's custom mark as a tracked change, "
                    "so the mark was changed directly and rejecting changes does not restore it (Ctrl+Z undoes it). Tell the user."
                ),
            )
        return result


class FootnotesDelete(ToolWriterFootnoteBase):
    name: str | None = "footnote_delete"
    description: str = "Deletes an existing footnote or endnote based on its index (from footnote_list)."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "note": enum_param(NOTE_TYPES, "Whether to delete a footnote or an endnote."),
            "index": {"type": "integer", "description": "The 0-based index of the note to delete (from footnote_list)."},
        },
        "required": ["note", "index"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        note_type = kwargs["note"]
        index = kwargs["index"]
        notes, note, err = _note_at_index(ctx.doc, note_type, index)
        if err is not None:
            return err
        before = notes.getCount()
        _unused, recording = record_write(ctx.doc, ctx.ctx, lambda: note.getAnchor().setString(""))
        after = notes.getCount()
        # LibreOffice removes a note outright when it sits in the agent's own pending insertion, so check count first.
        if after < before:
            return {"status": "ok", "message": f"Successfully deleted {note_type} at index {index}."}
        if recording:
            result: dict[str, Any] = {"status": "ok"}
            flag_tracked_delete(result, f"{note_type} at index {index} is")
            return result
        return self._tool_error(
            f"Could not delete {note_type} at index {index}: it is still in the document.")


# Property sets from GetFootnoteSet() and GetEndnoteSet() in
# sw/source/core/unocore/unosett.cxx.
_ENDNOTE_SETTING_NAMES: tuple[str, ...] = (
    "Prefix",
    "Suffix",
    "StartAt",
    "NumberingType",
    "CharStyleName",
    "AnchorCharStyleName",
    "PageStyleName",
    "ParaStyleName",
)
_NOTE_SETTING_NAMES: dict[str, tuple[str, ...]] = {
    "endnote": _ENDNOTE_SETTING_NAMES,
    "footnote": _ENDNOTE_SETTING_NAMES
    + ("BeginNotice", "EndNotice", "PositionEndOfDoc", "FootnoteCounting"),
}
_START_AT_MAX = 32768  # UNO StartAt is sal_Int16 offset 0..32767 (unosett.cxx WID_START_AT).
# Default character style names for notes when a document has no notes yet and UNO returns "".
_NOTE_CHAR_STYLE_DEFAULTS: dict[tuple[str, str], str] = {
    ("footnote", "CharStyleName"): "Footnote Symbol",
    ("footnote", "AnchorCharStyleName"): "Footnote anchor",
    ("endnote", "CharStyleName"): "Endnote Symbol",
    ("endnote", "AnchorCharStyleName"): "Endnote anchor",
}
_NOTE_STYLE_FAMILIES: dict[str, str] = {
    "CharStyleName": "CharacterStyles",
    "AnchorCharStyleName": "CharacterStyles",
    "ParaStyleName": "ParagraphStyles",
    "PageStyleName": "PageStyles",
}


def _root_char_style_error(prop_name: str, style_name: str) -> dict[str, Any]:
    return make_tool_error(
        f"{prop_name} cannot use the root character style {style_name!r}; pass a named character style instead. "
        "Call style_list with family='CharacterStyles' to see the available styles.",
        code="STYLE_NOT_FOUND",
        top_level={"updated_properties": []},
        hint="Call style_list with family=CharacterStyles.",
    )


def _unkept_note_styles_error(
    not_kept: list[tuple[str, str, str, Any]],
    kept: list[str],
) -> dict[str, Any]:
    parts = [
        f"LibreOffice did not keep style {requested!r} for {prop_name} (it is now {actual!r})"
        for prop_name, _family, requested, actual in not_kept
    ]
    families = list(dict.fromkeys(family for _prop, family, _req, _act in not_kept))
    fam_hint = ", ".join(f"family='{f}'" for f in families)
    reason = (
        " LibreOffice lets a character style serve only one footnote or endnote setting; choose a different one."
        if "CharacterStyles" in families
        else ""
    )
    msg = f"{'; '.join(parts)}.{reason} Call style_list with {fam_hint} to see the available styles."
    if kept:
        msg = f"{msg} Updated: {', '.join(kept)}."
    return make_tool_error(
        msg,
        code="STYLE_NOT_FOUND",
        top_level={"updated_properties": kept},
        hint=f"Call style_list with {fam_hint}.",
    )


class FootnotesSettingsGet(ToolWriterFootnoteBase):
    name: str | None = "footnote_get_settings"
    description: str = (
        "Gets the current formatting and numbering settings for footnotes or endnotes. "
        "These include prefix, suffix, starting number (StartAt is the 1-based number shown on the first note), and styles."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"note": enum_param(NOTE_TYPES, "Whether to get settings for footnotes or endnotes.")},
        "required": ["note"],
    }
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        note_type = kwargs["note"]
        doc = ctx.doc

        settings = _note_api(doc, note_type, "settings")
        props = {name: settings.getPropertyValue(name) for name in _NOTE_SETTING_NAMES[note_type]}
        # UNO stores StartAt as 0-based m_nFootnoteOffset (sw/source/core/unocore/unosett.cxx
        # WID_START_AT), so offset 0 displays as 1.
        props["StartAt"] = props["StartAt"] + 1

        return {"status": "ok", "settings": props}


class FootnotesSettingsUpdate(ToolWriterFootnoteBase):
    name: str | None = "footnote_update_settings"
    description: str = (
        "Updates the formatting and numbering settings for footnotes or endnotes. "
        "You can specify which properties to change (e.g., Prefix, Suffix, StartAt, NumberingType). "
        "StartAt is the 1-based number shown on the first note (1 starts numbering at 1)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "note": enum_param(NOTE_TYPES, "Whether to update settings for footnotes or endnotes."),
            "properties": {
                "type": "object",
                "description": (
                    "A dictionary of properties to update (e.g., {'Prefix': '[', 'Suffix': ']', 'StartAt': 1}). "
                    "StartAt is 1-based (the displayed first note number)."
                ),
            },
        },
        "required": ["note", "properties"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        note_type = kwargs["note"]
        props_to_update = kwargs["properties"]
        valid_names = _NOTE_SETTING_NAMES[note_type]

        unknown = [name for name in props_to_update if name not in valid_names]
        if unknown:
            bad = ", ".join(repr(name) for name in unknown)
            allowed = ", ".join(valid_names)
            return self._tool_error(
                f"Unknown {note_type} setting(s): {bad}. Valid properties: {allowed}.",
                code="INVALID_PARAM",
                top_level={"updated_properties": []},
            )

        if "StartAt" in props_to_update:
            start_at = props_to_update["StartAt"]
            if isinstance(start_at, bool) or not isinstance(start_at, int) or not (1 <= start_at <= _START_AT_MAX):
                return self._tool_error(
                    f"StartAt must be an integer between 1 and {_START_AT_MAX} (the displayed first note number).",
                    code="INVALID_PARAM",
                    top_level={"updated_properties": []},
                )

        # SwXFootnoteProperties / SwXEndnoteProperties silently coerce wrong types via `>>=`
        # (erasing text settings or defaulting numeric ones) and ignore out-of-range values
        # (sw/source/core/unocore/unosett.cxx:314-395).
        for str_prop in ("Prefix", "Suffix", "BeginNotice", "EndNotice"):
            if str_prop in props_to_update and not isinstance(props_to_update[str_prop], str):
                return self._tool_error(
                    f"{str_prop} must be a string, got {type(props_to_update[str_prop]).__name__}.",
                    code="INVALID_PARAM",
                    top_level={"updated_properties": []},
                )
        for int_prop, (lo, hi) in (("NumberingType", (0, 32767)), ("FootnoteCounting", (0, 2))):
            if int_prop in props_to_update:
                val = props_to_update[int_prop]
                if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
                    return self._tool_error(
                        f"{int_prop} must be an integer between {lo} and {hi}, got {val!r}.",
                        code="INVALID_PARAM",
                        top_level={"updated_properties": []},
                    )
        if "PositionEndOfDoc" in props_to_update and not isinstance(props_to_update["PositionEndOfDoc"], bool):
            return self._tool_error(
                f"PositionEndOfDoc must be a boolean, got {type(props_to_update['PositionEndOfDoc']).__name__}.",
                code="INVALID_PARAM",
                top_level={"updated_properties": []},
            )

        doc = ctx.doc
        settings = _note_api(doc, note_type, "settings")
        # SwXFootnoteProperties / SwXEndnoteProperties silently keep the old style when
        # lcl_getCharFormat / lcl_GetParaStyle / lcl_GetPageDesc returns null
        # (sw/source/core/unocore/unosett.cxx:187-237). Check changed style names upfront before
        # any property is written, and record each style's programmatic name (getName ->
        # FillProgName, unostyle.cxx:1400-1416) so the post-write readback accepts both UI and
        # programmatic names.
        expected_styles: dict[str, tuple[str, str, str]] = {}
        style_families = None
        for prop_name, prop_val in props_to_update.items():
            family = _NOTE_STYLE_FAMILIES.get(prop_name)
            if family is None:
                continue
            # footnote_get_settings returns "" for unset styles, so round-tripping the dict with
            # another setting changed must leave unchanged style values alone. Passing "" when a
            # style is already set is still refused below because LibreOffice cannot clear it.
            if prop_val == settings.getPropertyValue(prop_name):
                continue
            if family == "CharacterStyles" and prop_val in (ROOT_CHAR_STYLE, NO_CHAR_STYLE_NAME):
                return _root_char_style_error(prop_name, prop_val)
            # Non-string and blank names must not reach missing_style_error / close_style_names
            # (non-strings lack .lower(), and "" matches every style name as a prefix).
            if not isinstance(prop_val, str) or not prop_val.strip():
                return make_tool_error(
                    f"Style {prop_val!r} is not a valid {family} style for {prop_name}. "
                    f"Call style_list with family='{family}' to see the available styles.",
                    code="STYLE_NOT_FOUND",
                    top_level={"updated_properties": []},
                    hint=f"Call style_list with family={family}.",
                )
            if style_families is None:
                style_families = doc.getStyleFamilies()
            style_family = style_families.getByName(family)
            if not style_family.hasByName(prop_val):
                err = missing_style_error(self, prop_val, family, style_family)
                err["message"] = (
                    f"{prop_name}: {err['message']} "
                    f"Call style_list with family='{family}' to see the available styles."
                )
                err["updated_properties"] = []
                return err
            expected_name = style_family.getByName(prop_val).getName()
            # lcl_getCharFormat (unosett.cxx:194) explicitly skips STR_POOLCHR_STANDARD ("Standard"),
            # so CharStyleName / AnchorCharStyleName silently ignore it (and its UI aliases) even
            # though CharacterStyles has it.
            if family == "CharacterStyles" and expected_name == ROOT_CHAR_STYLE:
                return _root_char_style_error(prop_name, prop_val)
            expected_styles[prop_name] = (family, prop_val, expected_name)

        # Reject assigning a character style already owned by the other note type, or by the
        # sibling slot when it uses its default style: lcl_ResetPoolIdForDocAndSync
        # (sw/source/core/doc/docftn.cxx:174-186) steals the pool id across all four slots, and
        # the post-write readback below cannot detect cross-note or default-style collisions.
        if any(family == "CharacterStyles" for family, _req, _exp in expected_styles.values()):
            other_note = "endnote" if note_type == "footnote" else "footnote"
            other_settings = _note_api(doc, other_note, "settings")
            other_char_styles: dict[str, str] = {}
            for slot in ("CharStyleName", "AnchorCharStyleName"):
                other_val = other_settings.getPropertyValue(slot) or _NOTE_CHAR_STYLE_DEFAULTS[(other_note, slot)]
                other_char_styles[other_val] = f"{other_note} {slot}"
            for prop_name, (family, requested, expected_name) in expected_styles.items():
                if family != "CharacterStyles":
                    continue
                owner = other_char_styles.get(expected_name)
                if owner is None:
                    sibling = "AnchorCharStyleName" if prop_name == "CharStyleName" else "CharStyleName"
                    sibling_default = _NOTE_CHAR_STYLE_DEFAULTS[(note_type, sibling)]
                    sibling_final = (
                        expected_styles[sibling][2]
                        if sibling in expected_styles
                        else (settings.getPropertyValue(sibling) or sibling_default)
                    )
                    if expected_name == sibling_default and sibling_final == sibling_default:
                        owner = f"{note_type} {sibling}"
                if owner is not None:
                    return make_tool_error(
                        f"{prop_name} cannot use {requested!r}: it is already assigned to {owner}. "
                        "LibreOffice lets a character style serve only one footnote or endnote setting; choose a different one. "
                        "Call style_list with family='CharacterStyles' to see the available styles.",
                        code="STYLE_NOT_FOUND",
                        top_level={"updated_properties": []},
                        hint="Call style_list with family=CharacterStyles.",
                    )

        # Also watch any already-set character style across the writes: writing one of
        # CharStyleName / AnchorCharStyleName can reset the other even when the other was
        # sent unchanged or omitted (lcl_ResetPoolIdForDocAndSync, sw/source/core/doc/docftn.cxx).
        # Skip empty values because LibreOffice fills unset defaults during writes.
        for prop_name in ("CharStyleName", "AnchorCharStyleName"):
            current = settings.getPropertyValue(prop_name)
            if current and prop_name not in expected_styles:
                expected_styles[prop_name] = ("CharacterStyles", current, current)

        undo_title = (
            _("WriterAgent: Update footnote settings")
            if note_type == "footnote"
            else _("WriterAgent: Update endnote settings")
        )

        updated_props: list[str] = []
        failed_prop: tuple[str, Any] | None = None
        group = UndoStepOrRollback(doc, undo_title)
        try:
            with group:
                for prop_name, prop_val in props_to_update.items():
                    # UNO StartAt is 0-based m_nFootnoteOffset (unosett.cxx WID_START_AT).
                    uno_val = prop_val - 1 if prop_name == "StartAt" else prop_val
                    failed_prop = (prop_name, prop_val)
                    default_style = _NOTE_CHAR_STYLE_DEFAULTS.get((note_type, prop_name))
                    old_style: str | None = None
                    # Skip the default write and custom undo entry for an empty round-tripped
                    # character style, because LibreOffice ignores "" on setPropertyValue.
                    if default_style is not None and uno_val:
                        old_style = settings.getPropertyValue(prop_name)
                        if not old_style:
                            old_style = default_style
                            settings.setPropertyValue(prop_name, old_style)
                    # StartAt and NumberingType are shorts; PyUNO converts a Python int.
                    settings.setPropertyValue(prop_name, uno_val)
                    if default_style is not None and uno_val and old_style != uno_val and group.entered:
                        # SwEndNoteInfo::SetCharFormat / SetAnchorCharFormat
                        # (sw/source/core/doc/docftn.cxx:189, :212) move the pool id between
                        # character styles, which SwUndoFootNoteInfo / SwUndoEndNoteInfo do
                        # not revert. Record a custom action inside the group so Undo and
                        # rollback restore the previous style.
                        add_undo_action(
                            doc.getUndoManager(),
                            undo_title,
                            partial(settings.setPropertyValue, prop_name, old_style),
                            partial(settings.setPropertyValue, prop_name, uno_val),
                        )
                    updated_props.append(prop_name)
        except (RollbackFailedError, UndoContextLeakError):
            raise
        except Exception as e:
            reraise_if_disposed(e)
            assert failed_prop is not None
            prop_name, prop_val = failed_prop
            msg = f"Failed to set property '{prop_name}' to '{prop_val}': {resolve_exception_message(e)}"
            if group.rolled_back:
                updated_props = []
            if updated_props:
                msg = f"{msg}. Already updated: {', '.join(updated_props)}."
            return self._tool_error(msg, top_level={"updated_properties": updated_props})

        # Read back every changed style and any previously set character style after all writes
        # finish so a later write that resets another slot is never reported as success.
        not_kept: list[tuple[str, str, str, Any]] = []
        for prop_name, (family, requested, expected_name) in expected_styles.items():
            actual = settings.getPropertyValue(prop_name)
            if actual != expected_name:
                not_kept.append((prop_name, family, requested, actual))
        if not_kept:
            dropped = {prop_name for prop_name, *_rest in not_kept}
            kept = [prop_name for prop_name in updated_props if prop_name not in dropped]
            return _unkept_note_styles_error(not_kept, kept)

        return {"status": "ok", "message": f"Successfully updated {note_type} settings.", "updated_properties": updated_props}
