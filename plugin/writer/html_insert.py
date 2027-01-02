# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Insert formatted content at the document beginning, end, caret or selection, as one undo step.

The StarWriter import engine and paragraph cleanup live in ``html_import``,
and the block-replace layer lives in ``html_block_replace``; this module only
routes each position to them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import UndoStepOrRollback
from plugin.doc.text_helpers import (
    clear_direct_numbering,
    cursor_spanning_range,
    imported_span,
    insert_start_anchor,
    iter_elements,
    live_insert_range,
    reset_direct_char_formatting,
)
from plugin.framework.errors import ToolExecutionError, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import supports_service
from . import field_restore, html_block_replace, html_import, html_import_styles, image_placeholders, record_changes, write_report
from .bookmark_restore import bookmarks_in_range, extend_recorded_bookmarks, recorded_range_bookmarks, struck_bookmark_names
from .edit_locks import open_edge_paragraph
from .nbsp_normalize import char_before_range, normalize_nbsp_text
from .table_nesting import TablesKeptApart, raise_if_range_hosts_nested_table


def _insert_block_at_cursor(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    apply_styles: bool = True,
    exit_list: bool = False,
) -> write_report.WriteReport:
    """Import block *content* at *cursor*, isolating a paragraph that starts with styled text.

    When *cursor* is collapsed at offset 0 of a non-empty paragraph starting with bold or a
    character style, open a fresh empty paragraph before it and keep only the direct character
    formatting shared by the whole host paragraph (without its bold or character style), so the
    new blocks match the surrounding paragraph look without inheriting the lead-in's bold or
    character style. The host's numbering restart, start value, and direct keep/split flags stay
    on the host paragraph, the original paragraph (with its runs, links, and bookmarks) is
    untouched, and the opened paragraph is dropped afterward (or joined forward when nothing was
    added).
    """
    if html_import.content_adds_nothing(content):
        return write_report.WriteReport(added_content=False)
    if html_import.starts_with_char_formatting(cursor):
        text_obj = cursor.getText()
        host = text_obj.createTextCursorByRange(cursor.getStart())
        host.gotoEndOfParagraph(True)
        keep = {
            name: value
            for name, value in html_import.uniform_direct_char_props(host).items()
            if not name.startswith("CharWeight") and name != "CharStyleName"
        }
        # The break below moves the numbering restart and direct keep/split flags onto the opened
        # paragraph, so read them first and put them back on the host paragraph.
        saved = html_import.capture_split_start_attrs(model, cursor)
        # LibreOffice's Redo does not replay a restored uncounted flag here, and restoring it
        # renumbers an inserted list.
        saved.pop("NumberingIsNumber", None)
        text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.gotoPreviousParagraph(False)
        reset_direct_char_formatting(cursor, keep)
        leftover = text_obj.createTextCursorByRange(cursor.getStart())
        if saved:
            host.gotoRange(cursor.getStart(), False)
            host.gotoNextParagraph(False)
            html_import.restore_split_start_attrs(model, text_obj, cursor, host, saved, clear_first=True)
        report = html_import.insert_mixed_or_plain_html(
            model, ctx, cursor, content, apply_styles=apply_styles, exit_list=exit_list
        )
        if report.added_content:
            html_import.drop_leftover_paragraph(
                leftover,
                merge_forward_after_table="<table" in content.lower(),
                model=model,
            )
        elif leftover.goRight(1, True) and leftover.getString() in html_import.PARAGRAPH_BREAKS:
            leftover.setString("")
        return report
    return html_import.insert_mixed_or_plain_html(
        model, ctx, cursor, content, apply_styles=apply_styles, exit_list=exit_list
    )


def insert_html_at_cursor(
    model: Any,
    ctx: Any,
    cursor: Any,
    unescaped_content: str,
    *,
    apply_styles: bool = True,
    exit_list: bool = False,
) -> write_report.WriteReport:
    """Insert HTML or plain text at *cursor* (public API for tools)."""
    should_exit = bool(exit_list and html_import.cursor_in_list(cursor))
    with (
        TablesKeptApart(model, unescaped_content),
        image_placeholders.keep_placeholder_images(model, unescaped_content, ctx=ctx) as content,
    ):
        return _insert_block_at_cursor(
            model, ctx, cursor, content, apply_styles=apply_styles, exit_list=should_exit
        )


def insert_html_after_paragraph(
    model: Any,
    ctx: Any,
    text_obj: Any,
    cursor: Any,
    content: str,
    *,
    apply_styles: bool = False,
) -> write_report.WriteReport:
    """Import block *content* as new paragraphs immediately after *cursor*'s paragraph.

    In LibreOffice ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx:571-574``),
    importing into an existing paragraph calls ``SplitNode`` twice at the insert point,
    and ``SwHTMLParser::Continue`` (``:766-805``) runs ``JoinNext`` on the node before
    the insert point, which merges the first imported block onto the text before
    *cursor*. Importing at the start of an empty paragraph avoids that merge, so this
    moves *cursor* to the end of its paragraph, inserts a paragraph break to open an
    empty paragraph, imports at its start, and drops the trailing leftover paragraph
    (merging forward when *content* contains a table). Any empty paragraph StarWriter
    leaves before a leading table is removed by ``insert_mixed_or_plain_html``.

    When *apply_styles* is True, block ``data-lo-style`` and ``data-lo-para`` are safe
    here because the import goes into a fresh empty paragraph and never merges.
    """
    if html_import.content_adds_nothing(content):
        return write_report.WriteReport(added_content=False)
    cursor.gotoEndOfParagraph(False)
    text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    # The import puts every block (each with its own break) BEFORE that paragraph,
    # which is then left over empty. This cursor stays at its start through the
    # import (checked live, also with a table next and at the end of the text).
    leftover = text_obj.createTextCursorByRange(cursor.getStart())
    has_table = "<table" in content.lower()
    # drop_leftover_paragraph can keep a trailing paragraph only after a table.
    start_anchor = insert_start_anchor(text_obj, cursor) if has_table else None
    skip = html_block_replace.elements_before_import(text_obj, start_anchor, cursor) if has_table else 0
    report = insert_html_at_cursor(
        model, ctx, cursor, content, apply_styles=apply_styles, exit_list=True
    )
    kept_table_tail = html_import.drop_leftover_paragraph(
        leftover, merge_forward_after_table=has_table
    )
    # With Track Changes on, the kept paragraph stays in the style it was opened with.
    if kept_table_tail and not record_changes.is_recording_changes(model):
        _match_trailing_paragraph_to_last_block(model, text_obj, start_anchor, skip, leftover)
    return report


def _cursor_paragraph_has_content(cursor: Any) -> bool:
    """True if the paragraph containing *cursor* has any text (spaces included) or a non-text portion."""
    def has_content() -> bool:
        text_obj = cursor.getText()
        para = text_obj.createTextCursorByRange(cursor.getStart())
        para.gotoStartOfParagraph(False)
        para.gotoEndOfParagraph(True)
        # A cursor enumerates paragraphs; the portions are one level down.
        return para.getString() != "" or any(
            html_import.paragraph_has_non_text_portion(p, ignore_markers=True)
            for p in iter_elements(para.createEnumeration())
        )

    # Fail safe: treat as non-empty so end-path prep still runs.
    return uno_read(has_content, True)


def _open_absorb_paragraph_at_end(
    text: Any, cursor: Any, *, recording: bool
) -> None:
    """Place *cursor* in a paragraph safe for styled HTML import (``apply_styles=True``) at document end.

    StarWriter HTML import behavior (verified with headed/native UNO probes):

    - **Paragraph start** (``target=beginning`` after ``gotoStart``): the first block does **not**
      merge into existing text, so no prep is needed here. Unrecorded inserts into a body that
      starts with a table, index or protected section, or ends with an index or protected
      section, first get an empty paragraph outside it (``open_edge_paragraph``).
    - **Paragraph end** (``target=end``) when the absorb paragraph has content: the first
      imported ``<p>`` *merges* into that paragraph, so applying ``data-lo-style`` would restyle
      neighbor text. Insert ``PARAGRAPH_BREAK`` first; LibreOffice leaves the cursor in the new
      empty trailing paragraph, which the import then absorbs. The opened paragraph inherits the
      previous paragraph's direct font (weight, size, colour) on purpose, so appended text
      continues it. While recording a break is always opened, because absorbing an empty last
      paragraph would leave it in the import's style after Reject.
    - **Empty absorb paragraph** (blank doc / already-empty trailing, when not recording): merge
      is harmless — no prep. ``caret`` and ``beginning`` in an empty paragraph are handled by
      the caller in both modes.

    ``selection`` / ``search`` are not handled here: whole-paragraph block
    selections go through ``_replace_whole_paragraphs``, other non-collapsed
    selections are cleared by ``setString`` before import, a collapsed caret goes
    through ``_insert_at_caret``, and search replaces handle their own boundaries.
    """
    if not recording and not _cursor_paragraph_has_content(cursor):
        return
    # A failed break must not continue. The import would merge into the
    # neighbor paragraph and data-lo-style would restyle that text.
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)


def insert_inline_at_cursor(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    struck_bookmarks: frozenset[str] = frozenset(),
    deleted_keep: Mapping[str, Any] | None = None,
    deleted_mixed: Collection[str] = (),
) -> write_report.WriteReport:
    """Insert inline *content* at a collapsed *cursor* without splitting its paragraph.

    ``insert_html_at_cursor`` routes plain text through ``ensure_html_linebreaks``, which
    wraps it in ``<p>``: imported mid-paragraph, that ``<p>`` splits the host paragraph in
    two, so inserting "bem " before a word would leave "... bem" / "inteiro." as two paragraphs.
    Plain text goes in with ``insertString``; inline markup is imported RAW (no ``<p>``),
    the same way ``replace_single_range_with_content`` handles inline replacements, and takes
    the direct character look shared by the characters on either side of the caret (or of the
    single neighbour at a paragraph edge), as plain text does. *deleted_keep* and
    *deleted_mixed* carry a replaced selection's direct look into the single
    ``IsolateInlineImportCursor``. Returns a ``WriteReport`` carrying any unapplied
    ``data-lo-para`` names, formula outcomes, bookmark diagnostics, and struck-bookmark marker
    spans.
    """
    with image_placeholders.keep_placeholder_images(model, content, ctx=ctx) as swapped:
        # insertString writes literal text without an HTML parser, so decode complete
        # character references here while leaving incomplete ones like "&sect 2o" untouched.
        if not html_import.content_needs_html_import(swapped):
            plain = html_import_styles.decode_complete_character_references(swapped)
            if not plain:
                return write_report.WriteReport(added_content=False)
            if "\xa0" in plain:
                plain = normalize_nbsp_text(plain, prev_char=char_before_range(cursor))
            cursor.getText().insertString(cursor, plain, False)
            return write_report.WriteReport()
        prepped = html_import.prep_import_html(swapped, model, struck_bookmarks=struck_bookmarks)
        if html_import.content_adds_nothing(prepped.html):
            return write_report.WriteReport(added_content=False)
        text = cursor.getText()
        start_anchor = insert_start_anchor(text, cursor)
        with html_import.IsolateInlineImportCursor(
            model,
            text,
            cursor,
            deleted_keep=deleted_keep,
            deleted_mixed=deleted_mixed,
        ) as iso:
            missing_pictures = html_import.insert_raw_inline_html(
                model, text, cursor, prepped.html, keep=iso.keep
            )
        # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
        placed = html_import.finish_html_import(
            model,
            text,
            prepped,
            end=cursor,
            after_anchor=start_anchor,
            normalize_nbsp="\xa0" in prepped.html,
        )
        return write_report.WriteReport(
            unapplied_para=html_import_styles.unapplied_para_names_for_content(content),
            math=html_import.place_formulas(model, ctx, text, prepped.formulas, prepped.nonce),
            duplicate_bookmarks=list(prepped.bookmarks.dropped_duplicates),
            unplaced_bookmarks=placed.unplaced,
            bookmark_markers=placed.markers,
            missing_pictures=missing_pictures,
            dropped_datetimes=prepped.dropped_datetimes,
            # Judged from the HTML rather than cursor movement, because a bookmark or floating
            # picture can be added without moving the cursor; an unusual fragment LibreOffice
            # drops (e.g. <img> without src) therefore still counts as added.
            added_content=not html_import.content_adds_nothing(prepped.html),
        )


def without_trailing_break(rng: Any, *, trim_boundary_breaks: bool = False) -> Any:
    """Trim boundary paragraph breaks from a non-collapsed paragraph selection.

    Shift+Down or a drag past the line end leaves the selection ending at the
    next paragraph's start, whereas ``SwWrtShell::SelPara``
    (``sw/source/uibase/wrtsh/select.cxx``) stops at the paragraph end without
    the break. Without trimming that break, the range counts as partial and
    skips block styles (or deletes/strikes the break).

    When *trim_boundary_breaks* is True (block writes to a selection), also trim
    a break sitting right at either boundary even when only one edge hits a
    break—for instance a span selection inset past a one-character first
    paragraph (which starts after that character, at ``isEndOfParagraph()``,
    and would otherwise delete or strike the paragraph break before the second
    paragraph) or ending at the start of a one-character last paragraph.

    Directly after a table the crossed text is the whole table, and at the
    start of the text ``goLeft`` returns False. Neither is a lone ``"\\n"``, so
    *rng* is returned unchanged. The caller passes only a non-collapsed range.
    When both trims meet inside one empty paragraph, the result is that
    paragraph's collapsed start, so the block write replaces the empty
    paragraph instead of joining its neighbours.
    """
    text = rng.getText()
    start = text.createTextCursorByRange(rng.getStart())
    end = text.createTextCursorByRange(rng.getEnd())
    trimmed_start = False
    if trim_boundary_breaks and start.isEndOfParagraph() and not start.isStartOfParagraph():
        if start.goRight(1, True) and start.getString() in html_import.PARAGRAPH_BREAKS:
            start.collapseToEnd()
            trimmed_start = True
        else:
            start.collapseToStart()
    trimmed_end = False
    if end.isStartOfParagraph() and (trim_boundary_breaks or start.isStartOfParagraph()):
        if end.goLeft(1, True) and end.getString() in html_import.PARAGRAPH_BREAKS:
            end.collapseToStart()
            trimmed_end = True
        else:
            end.collapseToEnd()
    if not (trimmed_start or trimmed_end):
        return rng
    if not trim_boundary_breaks or text.compareRegionStarts(start, end) == 1 or (
        start.isStartOfParagraph() and text.compareRegionStarts(start, end) == 0
    ):
        start.gotoRange(end.getStart(), True)
        return start
    return rng


def _insert_at_caret(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    apply_styles: bool,
) -> write_report.WriteReport:
    """Insert *content* at a collapsed *cursor* without splitting its paragraph.

    - Empty paragraph (when not recording): only non-block content reaches this branch,
      where importing at the start of an empty paragraph neither merges nor splits.
    - Inline content (no block markup and no real newline): insert inline via
      ``insert_inline_at_cursor`` so the host paragraph is not split by ``<p>`` wrapping.
    - Block content at paragraph start: ``_insert_block_at_cursor`` places new blocks
      before the paragraph without merging and isolates a bold or character-styled start.
    - Block content mid-paragraph or at paragraph end: move to after the paragraph via
      ``insert_html_after_paragraph``, marking ``snapped_to_paragraph`` when the caret
      was mid-paragraph.
    """
    if cursor.isStartOfParagraph() and cursor.isEndOfParagraph():
        return html_import.insert_mixed_or_plain_html(model, ctx, cursor, content, apply_styles=apply_styles)
    if not html_import_styles.content_is_block(content):
        return insert_inline_at_cursor(model, ctx, cursor, content)
    if cursor.isStartOfParagraph():
        return _insert_block_at_cursor(
            model, ctx, cursor, content, apply_styles=apply_styles, exit_list=html_import.cursor_in_list(cursor)
        )
    snapped = not cursor.isEndOfParagraph()
    report = insert_html_after_paragraph(
        model,
        ctx,
        cursor.getText(),
        cursor,
        content,
        apply_styles=apply_styles,
    )
    report.snapped_to_paragraph = snapped
    return report


def _should_insert_into_empty_paragraph(
    cursor: Any, content: str, *, recording: bool
) -> bool:
    """Return True when *cursor* sits in an empty paragraph that should open or absorb a line."""
    return (
        cursor.isStartOfParagraph()
        and cursor.isEndOfParagraph()
        and (recording or html_import_styles.content_is_block(content))
    )


def _resolve_selection_range(model: Any, selection: Any | None) -> tuple[Any, Any, Any]:
    """Return ``(rng, rng_text, cursor_at_start)`` for *selection* or the live view cursor."""
    # Explicit selection (such as a pinned Send-time cursor) skips the live view read.
    if selection is not None:
        rng = selection
    else:
        controller = uno_read(lambda: model.getCurrentController(), None)
        rng = live_insert_range(controller)[0]
    # None: the view has no caret (Print Preview). SwXTextViewCursor::getText
    # (sw/source/uibase/uno/unotxvw.cxx) raises when an object is selected.
    rng_text = uno_read(lambda: rng.getText(), None) if rng is not None else None
    if rng is None or rng_text is None:
        raise ToolExecutionError(
            "The selection is not text: a floating image, shape, frame or object, several objects, "
            "or a block of cells is selected, or the view has no caret (Print Preview). Nothing was "
            "changed. Select text with set_selection, use target='search' with old_content "
            "(position='after' inserts next to it), or use table_set_cell for cells.",
            code="SELECTION_NOT_TEXT",
        )
    cursor = rng_text.createTextCursorByRange(rng.getStart())
    # SwXCell::createXTextCursorByRangeImpl (sw/source/core/unocore/unotbl.cxx)
    # returns null when an endpoint sits outside the cell's text; a null cursor
    # cannot be inserted at.
    if cursor is None or rng_text.createTextCursorByRange(rng.getEnd()) is None:
        raise ToolExecutionError(
            "The selection starts in a table and ends outside it; nothing was "
            "changed. Use target='full_document' if the whole document is "
            "selected, otherwise target='search' with old_content.",
            code="SELECTION_SPANS_TABLE",
        )
    return rng, rng_text, cursor


def _match_trailing_paragraph_to_last_block(
    model: Any,
    text: Any,
    start_anchor: Any,
    skip: int,
    tail: Any,
) -> None:
    """Give a trailing empty paragraph kept after an appended table the preceding block's follow style.

    A Writer text cannot end with a table, so ``drop_leftover_paragraph`` leaves the empty absorb
    paragraph behind with the style (and list numbering) inherited from before the call. When the
    call imported at least one paragraph before the trailing table, match that paragraph's
    ``FollowStyle`` (and clear direct numbering if that paragraph is not in a list) so appending
    ``[paragraph, table]`` in one call matches the paragraph style of appending them in two calls.
    """
    prev_para = next(
        (
            el
            for el in reversed(html_block_replace.elements_in_span(text, start_anchor, tail, skip=skip))
            if supports_service(el, "com.sun.star.text.Paragraph")
            and text.compareRegionStarts(el.getStart(), tail.getStart()) != 0
        ),
        None,
    )
    if prev_para is None:
        return
    prev_style = prev_para.getPropertyValue("ParaStyleName")
    follow = model.getStyleFamilies().getByName("ParagraphStyles").getByName(prev_style).getPropertyValue("FollowStyle")
    if follow and tail.getPropertyValue("ParaStyleName") != follow:
        html_import.set_style_keeping_direct(model, tail, follow)
    if not prev_para.getPropertyValue("NumberingStyleName"):
        clear_direct_numbering(tail)


def _insert_at_end(
    model: Any,
    ctx: Any,
    content: str,
    *,
    recording: bool,
) -> write_report.WriteReport:
    """Insert *content* at the end of the document body."""
    if html_import.content_adds_nothing(content):
        return write_report.WriteReport(added_content=False)
    open_edge_paragraph(model, "end")
    text = model.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    # Honor data-lo-style after absorb prep (see _open_absorb_paragraph_at_end);
    # import_and_drop_leftover defaults to apply_styles=True. Clear inherited list
    # numbering on appended non-list blocks when the document ends in a list item.
    _open_absorb_paragraph_at_end(text, cursor, recording=recording)
    start_anchor = insert_start_anchor(text, cursor) if not recording else None
    skip = html_block_replace.elements_before_import(text, start_anchor, cursor) if not recording else 0
    report = html_import.import_and_drop_leftover(
        model, ctx, cursor, content, exit_list=html_import.cursor_in_list(cursor)
    )
    # With Track Changes on, the kept paragraph stays in the style it was opened with.
    if not recording and report.kept_table_tail:
        tail = text.createTextCursor()
        tail.gotoEnd(False)
        _match_trailing_paragraph_to_last_block(model, text, start_anchor, skip, tail)
    return report


def _insert_at_beginning(
    model: Any,
    ctx: Any,
    content: str,
    *,
    recording: bool,
) -> write_report.WriteReport:
    """Insert *content* at the beginning of the document body."""
    if html_import.content_adds_nothing(content):
        return write_report.WriteReport(added_content=False)
    text = model.getText()
    created = open_edge_paragraph(model, "beginning")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    if created or _should_insert_into_empty_paragraph(cursor, content, recording=recording):
        return html_block_replace.insert_into_empty_paragraph(
            model, ctx, cursor, content, apply_styles=True, recording=recording
        )
    return _insert_block_at_cursor(
        model, ctx, cursor, content, apply_styles=True, exit_list=html_import.cursor_in_list(cursor)
    )


def _delete_selection(model: Any, rng: Any, *, recording: bool) -> None:
    """Clear *rng*, using a forward cursor and keeping comments when recording a tracked deletion.

    A selection range has its Point at its start: ``MarkManager::makeMark``
    (``sw/source/core/doc/docbm.cxx``) stores the start as the mark position,
    ``SwXTextRange::GetPositions`` (``sw/source/core/unocore/unoobj2.cxx``) makes
    that the Point, and ``clone_text_range`` keeps it. A tracked deletion
    keeps that direction. When it starts mid-paragraph,
    ``DocumentRedlineManager::AppendRedline`` (tdf#119571) splits it per
    paragraph and attaches ``SwRedlineExtraData_FormatColl``; rejecting a part
    that ends after a table steps the Mark back onto the table's end node in
    ``SwRedlineExtraData_FormatColl::Reject`` (``sw/source/core/doc/docredln.cxx``)
    and dereferences a null content node (only the Point-side branch has the
    tdf#147507 check). ``cursor_spanning_range`` puts the Point at the end, and
    ``strike_keeping_comments`` strikes around any comment anchor character.
    Only a recorded deletion keeps the direction in its Delete redline, so
    with Track Changes off *rng* deletes itself as before.
    """
    if not recording:
        rng.setString("")
        return
    record_changes.strike_keeping_comments(model, cursor_spanning_range(rng))


def _insert_at_selection(
    model: Any,
    ctx: Any,
    content: str,
    selection: Any | None,
    *,
    recording: bool,
    trim_boundary_breaks: bool,
    kept_originals: Sequence[Any] = (),
) -> write_report.WriteReport:
    """Insert or replace *content* at the resolved text selection or caret."""
    rng, rng_text, cursor = _resolve_selection_range(model, selection)
    # A collapsed range is the user's caret.
    caret = rng_text.compareRegionStarts(rng.getStart(), rng.getEnd()) == 0
    raise_if_range_hosts_nested_table(rng)
    is_block = html_import_styles.content_is_block(content)
    if caret:
        # Block content at a caret inserts whole new paragraphs (or replaces an empty paragraph),
        # so block data-lo-* attributes never restyle neighbor text.
        styled, note = (
            (True, None)
            if is_block
            else html_block_replace.lo_style_for_replaced_range(content, rng)
        )
        rng.setString("")
        if _should_insert_into_empty_paragraph(cursor, content, recording=recording):
            report = html_block_replace.insert_into_empty_paragraph(
                model, ctx, cursor, content, apply_styles=styled, recording=recording
            )
        else:
            report = _insert_at_caret(model, ctx, cursor, content, styled)
        if note:
            report.style_skips.append(note)
        return report

    # Trim a lone trailing break (Shift+Down), plus any break sitting at a selection edge when
    # the content is block either before image/character-reference preparation or after it, so
    # an inset start/end past a one-character paragraph counts as whole-paragraph and the write
    # never reaches a break that _edit_selection's checks excluded.
    rng = without_trailing_break(rng, trim_boundary_breaks=is_block or trim_boundary_breaks)
    if not recording:
        image_placeholders.dispose_rebuilt_frames(rng, content, keep=kept_originals)
    cursor = rng_text.createTextCursorByRange(rng.getStart())
    # Inline content (plain text or inline tags, no newline)
    # replaces the selection in place, like typing over it. Otherwise
    # ensure_html_linebreaks wraps it in <p>, which splits the host
    # paragraph on import (SwHTMLParser::CallParser in
    # sw/source/filter/html/swhtml.cxx).
    if not is_block:
        if recording:
            extend_bms = recorded_range_bookmarks(model, rng)
            struck_bms = struck_bookmark_names(bookmarks_in_range(rng), extend_bms)
            kept_fields = field_restore.range_fields(model, rng)
        else:
            extend_bms = []
            struck_bms = frozenset()
            kept_fields = None
        if recording and html_import.within_one_paragraph(rng):
            # Insert after the struck text so plain text inherits its character
            # formatting. Multi-paragraph ranges keep inserting at the start so
            # Accept keeps the first paragraph's style rather than the last's
            # (sw_GetJoinFlags in sw/source/core/doc/docedt.cxx).
            cursor = rng.getText().createTextCursorByRange(rng.getEnd())
        needs_import = html_import.content_needs_html_import(content)
        deleted_keep: dict[str, Any] | None = None
        deleted_mixed: frozenset[str] = frozenset()
        if not recording and needs_import:
            deleted_keep, deleted_mixed = html_import.uniform_direct_char_look(rng)
        _delete_selection(model, rng, recording=recording)
        start_anchor = insert_start_anchor(cursor.getText(), cursor) if extend_bms or kept_fields is not None else None
        # A selection has no old_content that could ask for emphasis to go, so bold,
        # italic, underline, strikethrough, character style and superscript/subscript stay
        # (new HTML can turn off direct bold, italic, underline and strikethrough, or switch sup/sub).
        report = insert_inline_at_cursor(
            model,
            ctx,
            cursor,
            content,
            struck_bookmarks=struck_bms,
            deleted_keep=deleted_keep,
            deleted_mixed=deleted_mixed,
        )
        if kept_fields is not None and content:
            text_obj = cursor.getText()
            field_restore.restore_flattened_fields(
                model,
                text_obj,
                kept_fields,
                list(iter_elements(imported_span(text_obj, start_anchor, cursor).createEnumeration())),
            )
        if extend_bms and content:
            extend_recorded_bookmarks(
                model, cursor.getText(), extend_bms, start_anchor, cursor, markers=report.bookmark_markers
            )
        return report

    # Whole-paragraph block selections go through _replace_whole_paragraphs.
    plan = html_block_replace.block_range_replace_flags(model, rng, content)
    # Skip enumeration when content has no <table>.
    old_table_names = html_import.range_table_names(rng) if "<table" in content.lower() else []
    if not plan.whole_paragraphs:
        _delete_selection(model, rng, recording=recording)
    return html_block_replace.import_block_range_replace(
        model, ctx, rng, cursor, content, plan, old_table_names=old_table_names
    )


def insert_content_at_position(
    model: Any,
    ctx: Any,
    content: str,
    position: str,
    *,
    selection: Any | None = None,
) -> write_report.WriteReport:
    """Insert formatted content at *position* (``'beginning'``, ``'end'``, or ``'selection'``).

    The whole insert runs as one undo step and is rolled back on failure, unless an outer
    undo group is open, which then owns the rollback; with undo locked it raises
    ``UNDO_UNAVAILABLE`` and inserts nothing.
    When ``position == 'selection'`` and the insert point is a collapsed caret (or a single
    selected as-character object, which counts as a caret just after it), inline
    content is inserted at the caret without splitting its paragraph, and block content
    is placed as new paragraphs after the caret's paragraph (or before it when at
    paragraph start), setting ``snapped_to_paragraph`` on the returned report if the
    caret was mid-paragraph. When recording, an insert at a caret in an empty paragraph
    or at ``'beginning'`` when the first paragraph is empty opens a fresh paragraph after
    the empty one so Reject restores its style and direct formatting; when not recording,
    ``'beginning'`` and ``'end'`` first get an empty paragraph where the body edge needs one
    (``open_edge_paragraph``), and block content (or any content placed into
    that paragraph) replaces the empty paragraph instead of leaving an empty trailing line. When the selection is non-collapsed and *content* is inline
    (no block markup, no real newline), it replaces the selection in place, keeping the
    host paragraph and its style with Track Changes on or off. Pass *selection* to act
    on an explicit text range (such as a pinned Send-time selection) instead of reading
    the live view.

    Returns the WriteReport for this insert. ``style_skips`` gets the skip code only
    for ``'selection'`` when a ``data-lo-style`` attribute could not be applied due to a
    partial match.
    """
    replaced_range = None
    unshown_range = None
    block_trim = False
    if position == "selection":
        rng, rng_text, _cursor = _resolve_selection_range(model, selection)
        if rng_text.compareRegionStarts(rng.getStart(), rng.getEnd()) != 0:
            replaced_range = without_trailing_break(rng)
            block_trim = html_import_styles.content_is_block(content)
            # Match the trim _insert_at_selection applies before clearing, so a paragraph the
            # block write leaves untouched is not treated as covered.
            unshown_range = (
                without_trailing_break(rng, trim_boundary_breaks=True)
                if block_trim
                else replaced_range
            )
    placeholders = image_placeholders.keep_placeholder_images(
        model,
        content,
        ctx=ctx,
        target_range=replaced_range,
        unshown_frames_range=unshown_range,
    )
    with (
        UndoStepOrRollback(model, _("WriterAgent: Insert result"), what="this insert"),
        TablesKeptApart(model, content),
        placeholders as swapped,
    ):
        prepared = html_import_styles.normalize_character_references(swapped)
        recording = record_changes.is_recording_changes(model)
        if position == "end":
            return _insert_at_end(model, ctx, prepared, recording=recording)
        if position == "beginning":
            return _insert_at_beginning(model, ctx, prepared, recording=recording)
        if position == "selection":
            return _insert_at_selection(
                model,
                ctx,
                prepared,
                selection,
                recording=recording,
                trim_boundary_breaks=block_trim,
                kept_originals=placeholders.kept_originals,
            )
        raise ToolExecutionError("Unknown position: %s" % position)
