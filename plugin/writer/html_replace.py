# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Replace the whole Writer body, one text range, or a header/footer text with formatted content.

``replace_full_document`` and ``replace_single_range_with_content`` are the
``apply_document_content`` entry points for ``full_document`` writes and for
search, selection and anchor replaces. ``replace_xtext_with_html`` is the
header/footer write behind ``page_set_header_footer_text``: the same StarWriter
insert as the body path, pointed at a region ``XText``, applying data-lo-style
and data-lo-para like a ``full_document`` write. The StarWriter import engine
they call lives in ``html_import``, the host-paragraph snapshot and restore in
``host_para_props``, and the block-replace plan and range replace in
``html_block_replace``.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Any, Iterator, Mapping, NamedTuple, Sequence, cast

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore
from com.sun.star.text.RelOrientation import PAGE_FRAME, PAGE_PRINT_AREA, PAGE_PRINT_AREA_BOTTOM, PAGE_PRINT_AREA_TOP  # type: ignore

from plugin.doc.compound_undo import UndoStepOrRollback, add_undo_action, next_agent_edit_undo_title
from plugin.doc.text_helpers import (
    PROPERTY_READONLY,
    anchors_paragraph_objects,
    append_guard_paragraph,
    cell_paragraphs,
    clear_whole_text_keeping_shapes,
    drop_guard_paragraph,
    enumerable_range,
    guard_whole_text,
    imported_span,
    insert_start_anchor,
    iter_elements,
    paragraph_cursor,
    range_covers_whole_text,
    reset_direct_char_formatting,
    set_para_props,
    uniform_language,
)
from plugin.framework.errors import ToolExecutionError, best_effort, reraise_if_disposed, uno_read
from plugin.framework.uno_context import enum_has_more, supports_service, uno_any, uno_same
from . import (
    field_restore,
    host_para_props,
    html_block_replace,
    html_import,
    html_import_styles,
    image_placeholders,
    record_changes,
    write_report,
)
from .bookmark_restore import (
    bookmarks_in_range,
    dispose_bookmarks,
    extend_recorded_bookmarks,
    recorded_range_bookmarks,
    struck_bookmark_names,
)
from .edit_locks import (
    HORI_FULL,
    PARA_ADJUST_LEFT,
    PARA_ADJUST_START,
    TD_PARA_STYLE,
    inventory_range_objects,
    sections_at,
    table_has_formatting,
)
from .math.html_math_segment import html_fragment_contains_mixed_math
from .math.math_mml_export import read_starmath
from .paragraph_style_apply import apply_paragraph_style_preserving_direct_char
from .range_copy import is_graphic, region_shapes, set_table_column_separators, shape_name, writer_cell_position
from .record_changes import deletion_author_or_noop, strike_keeping_comments
from .table_nesting import TablesKeptApart, raise_if_range_hosts_nested_table

log = logging.getLogger("writeragent.writer")

# Vertical positions measured from the page, which do not change with the anchor paragraph.
_PAGE_RELATIONS = (PAGE_FRAME, PAGE_PRINT_AREA, PAGE_PRINT_AREA_BOTTOM, PAGE_PRINT_AREA_TOP)


def _restore_style_numbering_restart(
    model: Any,
    text_obj: Any,
    num_style: str,
    fmt: Mapping[str, Any],
) -> None:
    """Restore a captured style/chapter numbering restart on the first paragraph after any leading tables.

    Only style/chapter numbering (inherited, not set directly: ``NumberingStyleName`` absent
    from *fmt*) is handled; direct list numbering is not transferred because the replacement
    HTML declares its own lists via ``data-lo-list*``. Leading tables are skipped because
    ``delete_leading_tables`` leaves struck tables in the body while recording, and paragraphs
    that already have ``ParaIsNumberingRestart`` set are skipped so an explicit
    ``data-lo-list-restart`` (or the old paragraph's own restart) is not overwritten.
    """
    if "NumberingStyleName" in fmt or not fmt.get("ParaIsNumberingRestart"):
        return
    first = next(
        (
            el for el in iter_elements(text_obj.createEnumeration())
            if not supports_service(el, "com.sun.star.text.TextTable")
        ),
        None,
    )
    if (
        first is None
        or not supports_service(first, "com.sun.star.text.Paragraph")
        or str(first.getPropertyValue("NumberingStyleName") or "") != num_style
        or bool(first.getPropertyValue("ParaIsNumberingRestart"))
    ):
        return
    with record_changes.record_changes(model, False):
        html_import.restore_numbering(
            first,
            {k: fmt[k] for k in ("ParaIsNumberingRestart", "NumberingStartValue") if k in fmt},
        )


def _uniform_body_language(text: Any) -> dict[str, Any]:
    """Return the body's shared language when every non-table paragraph agrees, else ``{}``.

    Monolingual documents (for example a Portuguese contract under an en-US default) keep their
    language across a full rewrite, whereas bilingual or mixed-language documents do not stamp the
    first paragraph's language onto later paragraphs.
    """
    shared: dict[str, Any] | None = None
    first_any: dict[str, Any] | None = None
    for el in iter_elements(text.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            continue
        para_lang = uniform_language(el)
        if first_any is None:
            first_any = {} if any(v is None for v in para_lang.values()) else para_lang
        if not el.getString():
            continue
        if any(v is None for v in para_lang.values()):
            return {}
        if shared is None:
            shared = para_lang
        elif para_lang != shared:
            return {}
    return shared if shared is not None else (first_any or {})


def replace_full_document(
    model: Any,
    ctx: Any,
    content: str,
    *,
    kept_images: tuple[str, list[Any]] | None = None,
    leading_table_names: Sequence[str] = (),
) -> write_report.WriteReport:
    """Clear the document and insert *content*.

    Leading tables outside sections are out of reach of the body cursor
    (``SwXTextCursor::gotoStart`` steps past them), so ``_edit_full_document``
    deletes them first with ``delete_leading_tables``; tables inside a leading
    section go with the section.
    """
    with (
        TablesKeptApart(model, content),
        image_placeholders.keep_placeholder_images(
            model, content, ctx=ctx, full_document=True, pre_swapped=kept_images,
        ) as swapped,
    ):
        content = html_import_styles.normalize_character_references(swapped)

        text = model.getText()
        auto_list_rules = html_import_styles.collect_auto_list_rules(model, text, content)
        cursor = text.createTextCursor()
        recording = record_changes.is_recording_changes(model)
        cursor.gotoStart(False)
        # Keep the document's language only when every non-table body paragraph agrees
        # (monolingual docs); drop it for bilingual or mixed-language docs so the first
        # paragraph's language is not stamped onto later paragraphs.
        language = _uniform_body_language(text)
        # Leading tables outside sections are already deleted or struck (delete_leading_tables).
        # A table inside a section counts as the start: gotoStart would step past that section.
        first = next(
            (
                el for el in iter_elements(text.createEnumeration())
                if not supports_service(el, "com.sun.star.text.TextTable") or sections_at(el)
            ),
            None,
        )
        leading = sections_at(first)
        has_content = bool(content.strip())
        ends_with_table = has_content and html_block_replace.content_ends_with_table(content)
        cursor.gotoEnd(False)
        old_trailing_style = (
            uno_read(lambda: cursor.getPropertyValue("ParaStyleName"), None)
            if ends_with_table and not recording
            else None
        )
        trailing = sections_at(cursor) if recording else []
        # Snapshot before the untracked leading/trailing paragraphs below so the element count matches the old body.
        whole_body = text.createTextCursor()
        whole_body.gotoEnd(True)
        hosts = host_para_props.range_host_paragraphs(whole_body)
        extend_bms = recorded_range_bookmarks(model, whole_body, full_text=text) if recording else []
        kept_fields = field_restore.range_fields(model, whole_body) if recording else None
        # The deletion has to start and end outside any section: a section is removed only when it is
        # enclosed whole, and SwRangeRedline::HasValidRange (sw/source/core/doc/docredln.cxx) rejects a
        # recorded deletion whose ends lie in different sections, so nothing or only part is struck.
        # Only a recorded deletion needs the trailing paragraph because an untracked delete joins
        # across section boundaries (SwContentNode::CanJoinNext, node.cxx). Untracked, because
        # LibreOffice cannot track a paragraph next to a section boundary; Reject keeps these
        # paragraphs. Created inline: a held SwXParagraph breaks later enumeration
        # (SwXParagraph::attachToText).
        with record_changes.record_changes(model, False):
            if leading and first is not None:
                page_style = first.getPropertyValue("PageDescName")
                page_number = first.getPropertyValue("PageNumberOffset")
                text.insertTextContentBefore(model.createInstance("com.sun.star.text.Paragraph"), leading[-1])
                if page_style:
                    cursor.gotoStart(False)
                    cursor.setPropertyValue("PageDescName", page_style)
                    cursor.setPropertyValue("PageNumberOffset", page_number)
            if trailing:
                text.insertTextContentAfter(model.createInstance("com.sun.star.text.Paragraph"), trailing[-1])
        cursor.gotoStart(False)
        # Capture before html_import.drop_absorb_paragraph_props resets paragraph 1 to Standard;
        # NumberingStyleName is read separately because html_import.numbering_format omits non-direct style names.
        heading_num_style = str(cursor.getPropertyValue("NumberingStyleName") or "")
        heading_num_fmt = html_import.numbering_format(cursor)
        one_paragraph = not text.createTextCursorByRange(cursor).gotoNextParagraph(False)
        cursor.gotoEnd(True)
        # Skip enumeration when content has no <table>. Tables already struck by an earlier
        # recorded write (or by delete_leading_tables in this one, whose names come in
        # leading_table_names) are left out, so the old names line up one to one with the
        # tables the read showed. Computed before the empty-body early return so a
        # table-only document still pairs its struck leading table.
        old_table_names = (
            [*leading_table_names, *html_import.range_table_names(text, model=model)]
            if "<table" in content.lower()
            else []
        )
        # When the body is empty (either blank or only struck leading tables), an insert ending at
        # offset 0 of the empty node makes sw_GetJoinFlags keep the first imported node on Reject;
        # place it in a fresh paragraph after the empty one (leaving one leading empty paragraph on Accept).
        if recording and one_paragraph and cursor.getString() == "":
            return html_block_replace.insert_into_empty_paragraph(
                model,
                ctx,
                cursor,
                content,
                apply_styles=True,
                recording=True,
                old_table_names=old_table_names,
            )
        # A reset on an emptied paragraph cannot be undone exactly (SwUndoResetAttr::UndoImpl,
        # sw/source/core/undo/unattr.cxx, calls DontExpandFormat, which turns paragraph attributes
        # into text attributes via FormatToTextAttr), so Undo would bring a lone paragraph back
        # without its font, size and language. Undo restores several paragraphs with their own
        # formatting, and resetting a long document first doubles the delete time.
        reset_first = one_paragraph and not recording
        if reset_first:
            reset_direct_char_formatting(cursor, language)
        saved_bookmarks = bookmarks_in_range(cursor)
        replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bookmarks)
        struck_bm_names = struck_bookmark_names(saved_bookmarks, extend_bms) if recording else frozenset()
        with deletion_author_or_noop(model, cursor, strict=True):  # author the deletion distinctly (split by-author coloring)
            strike_keeping_comments(model, cursor)
        if not recording and replaced_bm_names:
            dispose_bookmarks(model, replaced_bm_names)
        cursor.gotoStart(False)
        struck_first: Any = None
        if recording:
            # In review mode the deleted text stays in place, and an import at
            # its start takes the character formatting of the first old
            # paragraph as direct formatting -- a document opening with an 18pt
            # bold heading comes back 18pt bold throughout (reproduced live;
            # the data-lo-style pass then keeps it as a "hand-set" override).
            # Import into a fresh empty paragraph opened before the deleted
            # text, then drop that paragraph if it is left over empty
            # (`drop_leftover_paragraph`).
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.goLeft(1, False)
            if extend_bms:
                struck_first = text.createTextCursorByRange(cursor.getStart())
                struck_first.gotoNextParagraph(False)
        # Untracked: the fresh paragraph is new, so a recorded reset would add a FORMAT redline; the
        # struck text below keeps its direct props for Reject. Character formatting and style
        # attributes left on the paragraph would become direct formatting on every imported paragraph.
        with record_changes.record_changes(model, False):
            style_changed = html_import.drop_absorb_paragraph_props(cursor, reset_style=has_content)
            if not reset_first or style_changed:
                reset_direct_char_formatting(cursor, language)
        anchor = insert_start_anchor(text, cursor)
        skip = html_block_replace.elements_before_import(text, anchor, cursor)
        report = html_import.import_and_drop_leftover(
            model,
            ctx,
            cursor,
            content,
            replaced_bookmarks=replaced_bm_names,
            struck_bookmarks=struck_bm_names,
            auto_list_rules=auto_list_rules,
            old_table_names=old_table_names,
        )
        # html_import.drop_absorb_paragraph_props already cleared the target, so nothing was stamped.
        new_elems: list[Any] | None = None
        if host_para_props.hosts_have_props(hosts):
            new_elems = html_block_replace.elements_in_span(text, anchor, cursor, skip=skip)
            host_para_props.restore_host_para_props(
                model,
                new_elems,
                hosts,
                content,
                stamped={},
                first_host_kept=False,
            )
        if kept_fields is not None and report.added_content:
            field_restore.restore_flattened_fields(
                model,
                text,
                kept_fields,
                html_block_replace.elements_in_span(text, anchor, cursor, skip=skip) if new_elems is None else new_elems,
            )
        if not recording:
            host_para_props.raise_if_direct_breaks_lost(
                hosts,
                (lambda: html_block_replace.elements_in_span(text, anchor, cursor, skip=skip)) if new_elems is None else new_elems,
                first_host_kept=False,
                full_document=True,
            )
        if recording and extend_bms and report.added_content:
            # The clip in extend_bookmarks_over_insert limits the mark to one new paragraph.
            extend_recorded_bookmarks(
                model,
                text,
                extend_bms,
                anchor,
                cursor,
                markers=report.bookmark_markers,
                block=True,
                before_struck=struck_first,
            )
        html_import.restore_trailing_table_para_style(text, old_trailing_style)
        _restore_style_numbering_restart(model, text, heading_num_style, heading_num_fmt)
        return report


def replace_single_range_with_content(
    model: Any,
    text_range: Any,
    content: str,
    ctx: Any,
    *,
    break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
    keep_deleted_emphasis: bool = True,
) -> write_report.WriteReport:
    """Replace the given text range with rendered *content* (HTML path).

    *keep_deleted_emphasis* is false when the search needle or an anchor had HTML
    tags. Bold, italic, underline and strikethrough of the deleted text are then
    left unrestored, so ``<b>two</b>`` replaced with ``<i>two</i>`` stays italic
    when only part of a paragraph is replaced.
    Returns the WriteReport for this replacement.
    """
    text_obj = text_range.getText()
    kept_shapes: list[tuple[Any, str, _ShapeAnchor]] = []
    old_hosts: tuple[host_para_props.HostPara | None, ...] = ()
    rep: write_report.WriteReport
    recording = record_changes.is_recording_changes(model)
    whole_text = not recording and range_covers_whole_text(text_obj, text_range)
    with (
        TablesKeptApart(model, content),
        image_placeholders.keep_placeholder_images(
            model,
            content,
            ctx=ctx,
            target_range=text_range,
            unshown_frames_range=None if whole_text else text_range,
        ) as swapped,
    ):
        prepared = html_import_styles.normalize_character_references(swapped)
        guard = None
        if whole_text:
            text_range, guard = guard_whole_text(text_obj, text_range)
        if guard is not None:
            # Carried frames follow their HTML wrapper, so they are neither restored
            # nor reported. Leave the guard's empty last paragraph out of the host snapshot.
            carried_ids = image_placeholders.carried_frame_ids(content)
            restore_shapes = [
                (shape, name)
                for shape, name in _uncarried_shapes(model, text_obj)
                if not image_placeholders.carries_frame_object(carried_ids, name)
            ]
            if restore_shapes:
                old_hosts = tuple(
                    host_para_props.HostPara("", {}, el.getString())
                    if supports_service(el, "com.sun.star.text.Paragraph")
                    else None
                    for el in list(iter_elements(text_obj.createEnumeration()))[:-1]
                )
            kept_shapes = [
                (shape, name, _shape_anchor(text_obj, shape))
                for shape, name in restore_shapes
            ]
            # One-paragraph HTML keeps a floating picture whose wrapper was dropped.
            # Rebuilt frames are disposed either way so an edited text box is not imported
            # beside the original.
            _dispose_replaced_at_para_objects(
                text_range,
                prepared,
                pictures=not html_import.within_one_paragraph(text_range),
            )

        # Detect a table-cell target up front (the cursor's TextTable property is set inside a cell).
        # Block/rich HTML import into a cell's nested XText can raise an empty RuntimeException; this
        # flag turns that opaque failure into a clear, actionable message below.
        in_table_cell = uno_read(lambda: text_obj.createTextCursorByRange(text_range.getStart()).getPropertyValue("TextTable") is not None, False)

        # Preserve the target paragraph format (style, direct layout, and list) for INLINE
        # replacements. The StarWriter HTML import resets the paragraph to a default body style
        # (demoting headings like "Heading 3" -> "Text body") and can drop direct paragraph
        # properties such as keep-with-next when replacing the whole paragraph. Inline content
        # (including inline math unless html_import_styles.content_is_block is True — one token
        # import would wrap it in <p> and split the host paragraph) is inserted without jumping
        # to the document end so we can restore the original format on the host paragraph.
        inline_preserve = not (
            html_import_styles.content_has_block_markup(prepared)
            or (html_fragment_contains_mixed_math(prepared) and html_import_styles.content_is_block(prepared))
        )
        saved_fmt = None
        if inline_preserve:
            saved_fmt = uno_read(
                lambda: html_import.paragraph_format(text_obj.createTextCursorByRange(text_range.getStart())),
                None,
            )

        cursor = text_obj.createTextCursorByRange(text_range)

        # setString on a host cell wipes nested TextTables — same refuse as table_set_cell.
        raise_if_range_hosts_nested_table(text_range)

        if saved_fmt is not None:
            saved_bms = bookmarks_in_range(text_range)
            extend_bms = recorded_range_bookmarks(model, text_range) if recording else []
            kept_fields = field_restore.range_fields(model, text_range) if recording else None
            replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bms)
            struck_bm_names = struck_bookmark_names(saved_bms, extend_bms) if recording else frozenset()
            deleted_keep: dict[str, Any] | None
            deleted_mixed: frozenset[str]
            if recording:
                deleted_keep, deleted_mixed = None, frozenset()
            else:
                deleted_keep, deleted_mixed = html_import.uniform_direct_char_look(cursor)
            with deletion_author_or_noop(model, cursor, strict=True):  # author the deletion distinctly (split by-author coloring)
                html_block_replace.clear_or_strike(model, cursor, keep_para_objects=guard is not None)
            prepped = html_import.prep_import_html(
                prepared,
                model,
                replaced_bookmarks=replaced_bm_names,
                struck_bookmarks=struck_bm_names,
            )
            # Only dispose surviving bookmarks that the replacement HTML actually recreates, so a
            # point bookmark at a mid-paragraph range end (kept by MarkManager::isDeleteMark,
            # sw/source/core/doc/docbm.cxx:994-995) survives when the new HTML omits its anchor.
            if not recording and replaced_bm_names:
                to_dispose = replaced_bm_names & prepped.bookmarks.claimed
                if to_dispose:
                    dispose_bookmarks(model, to_dispose)
            # While recording, the cursor still spans the struck text, and InsertFile
            # (SwUnoCursorHelper::InsertFile, sw/source/core/unocore/unocrsrhelper.cxx) runs
            # DeleteAndJoin on a selection before it reads the file. That second recorded deletion
            # over a struck paragraph mark makes one Undo drop the next list item out of its list.
            cursor.collapseToEnd()
            anchor = text_obj.createTextCursorByRange(cursor.getStart())
            # Insert the inline fragment RAW (do not route through ensure_html_linebreaks:
            # it does not recognise <span> as HTML and would wrap it in <p>, creating an
            # extra body paragraph). html_import.insert_raw_inline_html leaves cursor after the import,
            # so anchor (parked at the insert point) can end up after it too; both still lie in
            # the host paragraph, which restore_paragraph_format restores.
            start_anchor = insert_start_anchor(text_obj, cursor)
            with html_import.IsolateInlineImportCursor(
                model,
                text_obj,
                cursor,
                deleted_keep=deleted_keep,
                deleted_mixed=deleted_mixed,
                keep_deleted_emphasis=keep_deleted_emphasis,
            ):
                missing_pictures = html_import.insert_raw_inline_html(model, text_obj, cursor, prepped.html)
            # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
            placed = html_import.finish_html_import(
                model,
                text_obj,
                prepped.ruby_spans,
                prepped.nonce,
                end=cursor,
                after_anchor=start_anchor,
                marked_empty=prepped.marked_empty,
                marked_tabs=prepped.marked_tabs,
                marked_astral=prepped.marked_astral,
                marked_dropped_css=prepped.marked_dropped_css,
                marked_fields=prepped.marked_fields,
                bookmark_ranges=prepped.bookmarks.ranges,
                normalize_nbsp="\xa0" in prepped.html,
            )
            # Restore the saved paragraph format (style, direct layout, and list).
            # Skip it while Track Changes is recording: the recorded deletion above leaves the old text in
            # place as a tracked DELETE, and re-applying a paragraph style across the paragraph
            # spans that struck text, converting its DELETE redline into a FORMAT redline -- so
            # accepting the change would keep BOTH the old and new text. The inline import does not
            # demote the style here, so skipping the restore keeps a clean Delete + Insert pair.
            if not recording:
                def restore_format() -> None:
                    restore = text_obj.createTextCursorByRange(anchor.getStart())
                    html_import.restore_paragraph_format(model, restore, saved_fmt)

                best_effort(restore_format, "replace_single_range_with_content: could not restore paragraph format")
            # Run after restore_format so a style write cannot reset a centred display-math paragraph.
            math_entries = html_import.place_formulas(model, ctx, text_obj, prepped.formulas, prepped.nonce)
            if kept_fields is not None:
                field_restore.restore_flattened_fields(
                    model,
                    text_obj,
                    kept_fields,
                    list(iter_elements(imported_span(text_obj, start_anchor, cursor).createEnumeration())),
                )
            if extend_bms:
                # The inline import lands after the struck text, outside a bookmark that ends there.
                extend_recorded_bookmarks(
                    model, text_obj, extend_bms, start_anchor, cursor, markers=placed.markers
                )
            if guard is not None:
                _drop_guard_paragraph(model, text_obj, guard)
            # Inline content has no blocks, so data-lo-para exists only on stripped inline tags.
            skipped = html_import_styles.extract_block_lo_styles(prepared).skipped_para
            rep = write_report.WriteReport(
                unapplied_para=html_import_styles.declared_para_names(skipped),
                math=math_entries,
                duplicate_bookmarks=prepped.bookmarks.dropped_duplicates,
                unplaced_bookmarks=placed.unplaced,
                missing_pictures=missing_pictures,
                dropped_datetimes=prepped.dropped_datetimes,
            )
        else:
            # Shared by search and selection block replaces via html_block_replace.import_block_range_replace:
            # whole-paragraph ranges apply all data-lo-* attributes whether recording or not; partial
            # multi-paragraph ranges mask partial edge blocks and apply data-lo-* on inner whole blocks
            # (and, when not recording, rejoin the tail onto the last imported block with end_fmt).
            if inline_preserve:
                # Reached only if paragraph_format could not be read; carry hosts so this fallback
                # behaves like a normal partial plan for both host-property restore and break checks.
                log.debug("replace_single_range_with_content: paragraph_format could not be read; using block fallback")
                plan = html_block_replace.BlockReplacePlan(False, False, None, hosts=host_para_props.range_host_paragraphs(text_range))
            else:
                plan = html_block_replace.block_range_replace_flags(model, text_range, prepared)
            if not plan.whole_paragraphs:
                with deletion_author_or_noop(model, cursor, strict=True):  # author the deletion distinctly (split by-author coloring)
                    html_block_replace.clear_or_strike(model, cursor, keep_para_objects=guard is not None)
                # Same as the inline path above, plus insert_start_anchor must anchor past
                # the struck text so data-lo-style lands on the imported paragraphs.
                cursor.collapseToEnd()
            try:
                rep = html_block_replace.import_block_range_replace(
                    model,
                    ctx,
                    text_range,
                    cursor,
                    prepared,
                    plan,
                    break_error_code=break_error_code,
                    keep_para_objects=guard is not None,
                )
                if guard is not None:
                    _drop_guard_paragraph(model, text_obj, guard)
            except Exception as e:
                reraise_if_disposed(e)
                if isinstance(e, ToolExecutionError) and e.code in (
                    "MARKUP_IN_CONTROL",
                    "OBJECT_IN_REPLACE_RANGE",
                    "OBJECT_IN_ANCHOR_RANGE",
                ):
                    raise
                # Block/rich HTML into a table cell can raise an empty RuntimeException from the StarWriter
                # HTML import (nested-XText cursor mapping). Surface a clear, actionable message instead of
                # the opaque error; the atomic wrapper rolls back the partial edit either way.
                if in_table_cell and html_import_styles.content_has_block_markup(prepared):
                    raise ToolExecutionError(
                        "Rich/block HTML can't be inserted inside a table cell yet (the LibreOffice HTML "
                        "import mishandles nested cell text). Use plain text or inline tags only inside "
                        "table cells, or place block/rich content outside the table.",
                        code="TABLE_BLOCK_IN_CELL",
                    ) from e
                raise
    if kept_shapes:
        # Filter to still-live shapes before calling _moved_shapes: getAnchor() on a
        # deleted frame aborts LibreOffice, and on a deleted drawing shape returns None.
        live = [shape for shape, _anchor in region_shapes(model, text_obj)[0]]
        surviving = [
            entry for entry in kept_shapes if any(uno_same(entry[0], other) for other in live)
        ]
        # Whole-text HTML replace keeps the live shapes, but the import can park
        # an AT_PARAGRAPH object on the next paragraph. Carried frames follow
        # their wrapper. Other shapes follow their paragraph's surviving text;
        # the old position is used only when no text survives.
        elems = list(iter_elements(text_obj.createEnumeration()))
        pairs = host_para_props.pair_hosts_by_text(elems, old_hosts)
        text_survived = any(host is not None for _el, host in pairs)
        restore: list[tuple[Any, str, _ShapeAnchor]] = []
        moved_against: list[tuple[Any, str, int]] = []
        for shape, name, old in surviving:
            if not text_survived:
                restore.append((shape, name, old))
                moved_against.append((shape, name, old.para))
                continue
            old_host = old_hosts[old.para] if 0 <= old.para < len(old_hosts) else None
            new_idx = next(
                (
                    idx
                    for idx, (_el, host) in enumerate(pairs)
                    if host is not None and host is old_host
                ),
                None,
            )
            if new_idx is None:
                # The host line was deleted or did not pair. Leave the import's
                # placement and report the move.
                moved_against.append((shape, name, -2))
                continue
            # In the body the anchor paragraph decides which page the shape is on.
            restore.append((shape, name, old._replace(para=new_idx, page_positioned=False)))
            moved_against.append((shape, name, new_idx))
        _restore_kept_shape_anchors(model, text_obj, restore)
        rep.moved_shapes = _moved_shapes(text_obj, moved_against)
    return rep


def _dispose_replaced_at_para_objects(text_range: Any, prepared: str, *, pictures: bool) -> None:
    """Dispose rebuilt frames in *text_range*, and ``AT_PARAGRAPH`` pictures when *pictures* is true.

    ``keep_placeholder_images`` has already captured carried pictures and swapped unchanged frames
    for markers in *prepared*. Disposing frames whose wrappers remain in *prepared* (rebuilt by
    the HTML import because their inner text changed) keeps an edited text box from landing
    beside the original. When *pictures* is true, dropping a picture wrapper also deletes the
    live picture, and a new ``<img>`` does not leave a duplicate.
    """
    rebuilt = image_placeholders.carried_frame_ids(prepared)
    for el in iter_elements(enumerable_range(text_range).createEnumeration()):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        for obj in list(iter_elements(el.createContentEnumeration("com.sun.star.text.TextContent"))):
            if (pictures and is_graphic(obj)) or image_placeholders.carries_frame_object(
                rebuilt, shape_name(obj)
            ):
                obj.dispose()


def _elements_before_leftover(text_obj: Any, leftover: Any) -> list[Any]:
    """Top-level elements of *text_obj* imported before *leftover*, never crossing into struck content."""
    elems: list[Any] = []
    bound = leftover.getStart()
    for el in iter_elements(text_obj.createEnumeration()):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            elems.append(el)
            continue
        cmp = text_obj.compareRegionStarts(el.getStart(), bound)
        if cmp == -1:
            break
        if cmp == 0:
            if el.getString() or html_import.paragraph_has_non_text_portion(
                el, ignore_markers=True, ignore_bookmarks=True, ignore_at_char_frames=True
            ):
                elems.append(el)
            break
        elems.append(el)
        if text_obj.compareRegionStarts(el.getEnd(), bound) <= 0:
            break
    return elems


def _uncarried_shapes(model: Any, text_obj: Any) -> list[tuple[Any, str]]:
    """``(shape, name)`` for live shapes anchored in *text_obj* that its exported HTML does not hold.

    Pictures are in the HTML as ``<img>``, and an inline formula is there as TeX.
    """
    return [
        (shape, shape_name(shape))
        for shape, _anchor in region_shapes(model, text_obj)[0]
        if not is_graphic(shape)
        and not (shape.getPropertyValue("AnchorType").value == "AS_CHARACTER" and read_starmath(shape))
    ]


def _lost_shape_names(model: Any, text_obj: Any, shapes: list[tuple[Any, str]]) -> list[str]:
    """Names of *shapes* that are gone from *text_obj*, or that Accept All would remove."""
    if not shapes:
        return []
    live = [shape for shape, _anchor in region_shapes(model, text_obj)[0]]
    return [name for shape, name in shapes if not any(uno_same(shape, other) for other in live)]


def _anchor_paragraph(text_obj: Any, shape: Any) -> int:
    """Position of *shape*'s anchor paragraph among the paragraphs and tables of *text_obj*; -1 in a table cell."""
    anchor = shape.getAnchor()
    if not uno_same(anchor.getText(), text_obj):
        return -1
    return max(
        idx
        for idx, el in enumerate(iter_elements(text_obj.createEnumeration()))
        if supports_service(el, "com.sun.star.text.Paragraph")
        and text_obj.compareRegionStarts(el.getStart(), anchor.getStart()) >= 0
    )


def _moved_shapes(text_obj: Any, kept: Sequence[tuple[Any, str, int]]) -> list[str]:
    """Names of shapes in *kept* (``(shape, name, old_para)``) whose anchor paragraph changed."""
    return [
        name
        for shape, name, old in kept
        if shape.getPropertyValue("VertOrientRelation") not in _PAGE_RELATIONS
        and _anchor_paragraph(text_obj, shape) != old
    ]


class _ShapeAnchor(NamedTuple):
    """Where a kept shape sat before the rewrite."""

    para: int
    offset: int
    anchor_type: Any
    page_positioned: bool


def _anchor_offset_in_para(para: Any, anchor_start: Any) -> int:
    """Offset of *anchor_start* in *para*'s ``paragraph_portion_map`` text."""
    joined, offsets, portions = field_restore.paragraph_portion_map(para)
    text = para.getText()
    if text.compareRegionStarts(anchor_start, para.getEnd()) == 0:
        return len(joined)
    for idx, portion in enumerate(portions):
        # compareRegionStarts is 1 when the first start is earlier (SwXText::ComparePositions,
        # sw/source/core/unocore/unotext.cxx:925-935).
        if text.compareRegionStarts(portion.getStart(), anchor_start) < 0:
            continue
        if text.compareRegionStarts(portion.getEnd(), anchor_start) >= 0:
            continue
        if text.compareRegionStarts(portion.getStart(), anchor_start) == 0:
            return offsets[idx]
        if portion.getPropertyValue("TextPortionType") == "TextField":
            return offsets[idx]
        cur = text.createTextCursorByRange(portion.getStart())
        cur.gotoRange(anchor_start, True)
        return offsets[idx] + len(cur.getString())
    return len(joined)


def _cursor_at_para_offset(text_obj: Any, para: Any, offset: int) -> Any:
    """Collapsed cursor at *offset* in *para*, counting a field as one step."""
    joined, offsets, portions = field_restore.paragraph_portion_map(para)
    offset = min(max(offset, 0), len(joined))
    matched = field_restore.paragraph_match_cursor(text_obj, offsets, portions, offset, 0)
    if matched is not None:
        return text_obj.createTextCursorByRange(matched.getStart())
    return text_obj.createTextCursorByRange(para.getEnd())


def _shape_anchor(text_obj: Any, shape: Any) -> _ShapeAnchor:
    """Paragraph index, portion-map offset, and anchor type of *shape* in *text_obj*."""
    para = _anchor_paragraph(text_obj, shape)
    page_positioned = shape.getPropertyValue("VertOrientRelation") in _PAGE_RELATIONS
    offset = 0
    if para >= 0:
        elems = list(iter_elements(text_obj.createEnumeration()))
        if para < len(elems) and supports_service(elems[para], "com.sun.star.text.Paragraph"):
            offset = _anchor_offset_in_para(elems[para], shape.getAnchor().getStart())
    return _ShapeAnchor(para, offset, shape.getPropertyValue("AnchorType"), page_positioned)


def _move_shape_to_anchor(shape: Any, para_idx: int, offset: int) -> None:
    """Move *shape* to *para_idx* and *offset* in the text its anchor currently sits in."""
    text_obj = shape.getAnchor().getText()
    elems = list(iter_elements(text_obj.createEnumeration()))
    if para_idx < 0 or para_idx >= len(elems):
        return
    target_para = elems[para_idx]
    if not supports_service(target_para, "com.sun.star.text.Paragraph"):
        return
    cursor = _cursor_at_para_offset(text_obj, target_para, offset)
    if shape.getPropertySetInfo().hasPropertyByName("TextRange"):
        shape.setPropertyValue("TextRange", cursor)
    else:
        shape.attach(cursor)


def _restore_kept_shape_anchors(
    model: Any, text_obj: Any, kept: Sequence[tuple[Any, str, _ShapeAnchor]],
) -> None:
    """Put kept shapes back on the paragraph and offset they had before the rewrite.

    A text frame is moved with ``SwXFrame::attach``
    (``sw/source/core/unocore/unoframe.cxx:3120``). A drawing shape takes the new
    position through ``TextRange``; ``SwXShape::setPropertyValue`` writes that
    anchor with ``pFormat->SetFormatAttr`` and records no undo
    (``sw/source/core/unocore/unodraw.cxx:1189-1191``). LibreOffice's redo of
    ``attach`` restores the paragraph but not the character offset. Each move is
    recorded with ``add_undo_action``: Undo must first return the shape to where
    the import left it, or reversing the import deletes it. Switching
    ``AnchorType`` to ``AT_PAGE`` and back would rewrite alignment:
    ``SwDoc::ChgAnchor`` (``unodraw.cxx:1238``) calls
    ``SwAnchoredDrawObject::AdjustPositioningAttr``
    (``sw/source/core/layout/anchoreddrawobject.cxx:814-815``).
    """
    elems = list(iter_elements(text_obj.createEnumeration()))
    undo_manager = model.getUndoManager()
    title = next_agent_edit_undo_title()
    for shape, _name, old in kept:
        if old.page_positioned or old.para < 0 or old.para >= len(elems):
            continue
        target_para = elems[old.para]
        if not supports_service(target_para, "com.sun.star.text.Paragraph"):
            continue
        current = _shape_anchor(text_obj, shape)
        if current.para == old.para and current.offset == old.offset:
            continue
        _move_shape_to_anchor(shape, old.para, old.offset)
        add_undo_action(
            undo_manager,
            title,
            on_undo=partial(_move_shape_to_anchor, shape, current.para, current.offset),
            on_redo=partial(_move_shape_to_anchor, shape, old.para, old.offset),
        )


def _region_texts(text_obj: Any) -> Iterator[tuple[int, str, Any]]:
    """``(table index, cell name, XText)`` for the region and each table cell. Region is ``(-1, "")``."""
    yield -1, "", text_obj
    table_idx = 0
    for el in iter_elements(text_obj.createEnumeration()):
        if not supports_service(el, "com.sun.star.text.TextTable"):
            continue
        for cell_name in el.getCellNames():
            yield table_idx, cell_name, el.getCellByName(cell_name)
        table_idx += 1


def _text_paragraphs(xtext: Any, *, region: bool) -> list[Any]:
    """Paragraphs of *xtext*. Region text skips tables; a cell uses ``cell_paragraphs``."""
    if region:
        return [
            el for el in iter_elements(xtext.createEnumeration())
            if supports_service(el, "com.sun.star.text.Paragraph")
        ]
    return cell_paragraphs(xtext)


class _ControlSnap(NamedTuple):
    """Where a content control sat, and the writable properties to put back."""

    start: int
    end: int
    name: str
    props: tuple[tuple[str, Any], ...]


class _TextControlSnap(NamedTuple):
    table: int
    cell: str
    text: str
    controls: tuple[_ControlSnap, ...]


def _writable_control_props(control: Any) -> tuple[tuple[str, Any], ...]:
    """Writable properties of *control*. ``DateString`` is the only read-only name."""
    info = control.getPropertySetInfo()
    return tuple(
        (prop.Name, control.getPropertyValue(prop.Name))
        for prop in info.getProperties()
        if not (prop.Attributes & PROPERTY_READONLY)
    )


def _apply_control_props(control: Any, props: Sequence[tuple[str, Any]]) -> None:
    """Write *props* onto *control*. ``ListItems`` needs a typed sequence or Writer stores none."""
    for name, value in props:
        if name == "ListItems":
            # An empty list is the default on every control kind. Writing it makes
            # SwXContentControl::setPropertyValue turn DropDown on when neither ComboBox
            # nor DropDown is set (sw/source/core/unocore/unocontentcontrol.cxx:703-725).
            if value:
                uno.invoke(
                    control,
                    "setPropertyValue",
                    cast("Any", (name, uno_any("[][]com.sun.star.beans.PropertyValue", value))),
                )
        else:
            control.setPropertyValue(name, value)


def _controls_in_paragraph(para: Any, base: int) -> list[_ControlSnap]:
    """Content controls in *para*, including nested ones, with portion-map offsets."""
    found: list[_ControlSnap] = []

    def _walk(portion_enum: Any, pos: int) -> int:
        while enum_has_more(portion_enum):
            portion = portion_enum.nextElement()
            kind = portion.getPropertyValue("TextPortionType")
            if kind == "ContentControl":
                control = portion.getPropertyValue("ContentControl")
                # CreateXContentControl returns null when the control has no text node
                # (sw/source/core/unocore/unocontentcontrol.cxx:295-296).
                if control is None:
                    continue
                start = pos
                # Nested controls sit inside this span; walk them before advancing past the inner text.
                pos = _walk(control.createEnumeration(), pos)
                alias = str(control.getPropertyValue("Alias") or "")
                inner = control.getAnchor().getString()
                found.append(_ControlSnap(
                    base + start, base + pos, alias or inner or "(empty control)", _writable_control_props(control),
                ))
                continue
            if kind == "TextField":
                pos += 1
            else:
                pos += len(portion.getString())
        return pos

    _walk(para.createEnumeration(), 0)
    return found


def _snapshot_content_controls(text_obj: Any) -> list[_TextControlSnap]:
    """Record each content control's text, offsets, and writable properties."""
    saved: list[_TextControlSnap] = []
    for table, cell, xtext in _region_texts(text_obj):
        paragraphs = _text_paragraphs(xtext, region=table < 0)
        controls: list[_ControlSnap] = []
        base = 0
        texts: list[str] = []
        for para in paragraphs:
            joined = field_restore.paragraph_portion_map(para)[0]
            texts.append(joined)
            controls.extend(_controls_in_paragraph(para, base))
            base += len(joined) + 1
        if controls:
            saved.append(_TextControlSnap(table, cell, "\n".join(texts), tuple(controls)))
    return saved


def _restore_content_controls(
    model: Any, text_obj: Any, saved: Sequence[_TextControlSnap], tables: Sequence[Any],
) -> list[str]:
    """Wrap each saved control that ends its paragraph. Returns names of controls that were not put back.

    *tables* is the region's tables in order when the table count is unchanged, otherwise empty.
    Cell controls are matched by table position and cell name.
    """
    dropped: list[str] = []
    for snap in saved:
        if snap.table < 0:
            xtext = text_obj
        elif snap.table < len(tables) and snap.cell in tables[snap.table].getCellNames():
            xtext = tables[snap.table].getCellByName(snap.cell)
        else:
            dropped.extend(control.name for control in snap.controls)
            continue
        paragraphs = _text_paragraphs(xtext, region=snap.table < 0)
        para_bases: list[int] = []
        base = 0
        para_maps: list[tuple[Any, list[int], list[Any], str]] = []
        texts: list[str] = []
        for para in paragraphs:
            joined, offsets, portions = field_restore.paragraph_portion_map(para)
            para_bases.append(base)
            para_maps.append((para, offsets, portions, joined))
            texts.append(joined)
            base += len(joined) + 1
        new_text = "\n".join(texts)
        spans = [(control.start, control.end) for control in snap.controls]
        mapped = field_restore.kept_field_offsets(snap.text, spans, new_text)
        # Outer controls first: wrapping inserts hidden start and end characters, and an
        # outer selection that steps over an inner control's start character ends one short.
        # The snapshot lists inner controls first, so the list is reversed before the stable sort.
        ordered = sorted(
            reversed(list(zip(snap.controls, mapped))),
            key=lambda item: (item[0].start, -item[0].end),
        )
        for control, new_off in ordered:
            if new_off is None:
                dropped.append(control.name)
                continue
            para_idx = 0
            while para_idx + 1 < len(para_bases) and para_bases[para_idx + 1] <= new_off:
                para_idx += 1
            if para_idx >= len(para_maps):
                dropped.append(control.name)
                continue
            para, offsets, portions, joined = para_maps[para_idx]
            local = new_off - para_bases[para_idx]
            length = control.end - control.start
            # Restore only a control that ends its paragraph. Undo of a content-control
            # insert erases the start dummy character and leaves the end one
            # (SwTextNode::InsertHint, sw/source/core/txtnode/thints.cxx:1601-1617;
            # SwTextNode::DeleteAttributes, thints.cxx:1869-1875), so every later
            # Undo/Redo position to the right of that leftover is one off and Redo
            # deletes a following character. An empty span cannot be placed by offset.
            if control.start == control.end or local + length != len(joined):
                dropped.append(control.name)
                continue
            cursor = field_restore.paragraph_match_cursor(
                xtext, offsets, portions, local, length,
            )
            if cursor is None:
                dropped.append(control.name)
                continue
            placed = model.createInstance("com.sun.star.text.ContentControl")
            cursor.getText().insertTextContent(cursor, placed, True)
            _apply_control_props(placed, control.props)
            # Rebuild maps: wrapping adds a hidden start character that cursor steps count.
            joined, offsets, portions = field_restore.paragraph_portion_map(para)
            para_maps[para_idx] = (para, offsets, portions, joined)
    return dropped


def _drop_guard_paragraph(model: Any, text_obj: Any, guard: Any) -> None:
    """Remove the empty last paragraph, holding *guard*, that ``append_guard_paragraph`` added."""
    with record_changes.record_changes(model, False):
        drop_guard_paragraph(text_obj, guard)


def _clear_region(
    model: Any, text_obj: Any, *, reset_style: bool = True, keep_shapes: bool = False
) -> tuple[Any, Any, str | None, Any | None]:
    """Clear *text_obj* and return ``(import_cursor, leftover_cursor, old_style, guard)``.

    With *keep_shapes* the text is cleared by ``clear_whole_text_keeping_shapes`` in front of
    a guard paragraph from ``append_guard_paragraph``, and *guard* is that cursor, which the
    caller passes to ``_drop_guard_paragraph`` after the import. Floating pictures are disposed
    first when Track Changes is off, because the imported HTML brings them back.

    When *text_obj* starts or ends with a table, a text cursor cannot span it, so
    ``SwXText::setString`` (``sw/source/core/unocore/unotext.cxx``) is used. It
    appends empty helper paragraphs at the very start and very end of the text
    whenever it holds any table or section, so a leading helper exists even when
    only the last element is a table. While recording, that leading helper is
    merged forward (never ``dispose()``d, because a later Undo aborts LibreOffice)
    and an empty fresh paragraph is opened for the import. Both untracked and
    recorded paths clear direct paragraph properties, direct character formatting,
    and (when *reset_style* is True) switch the absorb paragraph to ``Standard``
    via ``drop_absorb_paragraph_props`` so leftover formatting from the old last
    paragraph or a custom style does not stamp imported blocks. *old_style* is the
    surviving paragraph's style before clearing when untracked, so a table-ending
    write can restore it on the mandatory trailing empty paragraph.
    """
    elements = list(iter_elements(text_obj.createEnumeration()))
    tables = [supports_service(el, "com.sun.star.text.TextTable") for el in elements]
    table_edge = bool(tables and (tables[0] or tables[-1]))
    recording = record_changes.is_recording_changes(model)
    one_paragraph = len(elements) == 1 and not tables[0]
    old_style: str | None = None
    if not recording:
        # Explicit table removal keeps the remaining paragraph's style, whereas
        # SwXText::setString alone resets it to Standard.
        for el, is_table in zip(elements, tables):
            if is_table:
                text_obj.removeTextContent(el)
        if one_paragraph:
            # Reset before setString("") so Undo restores the lone paragraph's character formatting.
            whole = text_obj.createTextCursor()
            whole.gotoStart(False)
            whole.gotoEnd(True)
            reset_direct_char_formatting(whole, {})
    guard: Any | None = None
    if keep_shapes and not (recording and table_edge):
        # Shapes are not re-anchored instead: SwXShape::setPropertyValue (TextRange,
        # sw/source/core/unocore/unodraw.cxx) records no undo, so a later restore records
        # Undo and Redo. Undo must first return the shape to where the import left it, or
        # reversing the import deletes it.
        # Pictures stay while recording because Writer does not track that delete and Reject All could not undo it.
        if not recording:
            for shape, anchor in region_shapes(model, text_obj)[0]:
                if (
                    is_graphic(shape)
                    and shape.getPropertyValue("AnchorType").value != "AS_CHARACTER"
                    and uno_same(anchor.getText(), text_obj)
                ):
                    shape.dispose()
        if text_obj.createTextCursorByRange(text_obj.getStart()).goRight(1, False):
            with record_changes.record_changes(model, False):
                guard = append_guard_paragraph(text_obj)[1]
            clear_whole_text_keeping_shapes(text_obj)
            # While recording, the struck text is still there.
            if not recording and not paragraph_cursor(text_obj, text_obj).isCollapsed():
                raise ToolExecutionError(
                    "The old text of the region could not be cleared around its shapes."
                )
    elif not recording or table_edge:
        text_obj.setString("")
    else:
        # Cursor clear avoids SwXText::setString's helper paragraphs when text_obj both
        # starts and ends with a paragraph, so Reject All restores the structure without extras.
        doomed = text_obj.createTextCursor()
        doomed.gotoStart(False)
        doomed.gotoEnd(True)
        doomed.setString("")
    # Create after clearing: createTextCursor() on a table-only region raises "no text available".
    cursor = text_obj.createTextCursor()
    cursor.gotoStart(False)
    if not recording:
        old_style = uno_read(lambda: cursor.getPropertyValue("ParaStyleName"), None)
        html_import.drop_absorb_paragraph_props(cursor, reset_style=reset_style)
        if not one_paragraph:
            reset_direct_char_formatting(cursor, {})
        return cursor, None, old_style, guard
    if table_edge:
        with record_changes.record_changes(model, False):
            _merge_empty_paragraph_forward(cursor)
        cursor.gotoStart(False)
    text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    cursor.goLeft(1, False)
    with record_changes.record_changes(model, False):
        html_import.drop_absorb_paragraph_props(cursor, reset_style=reset_style)
        reset_direct_char_formatting(cursor, {})
    return cursor, text_obj.createTextCursorByRange(cursor.getStart()), None, guard


def _merge_empty_paragraph_forward(cursor: Any) -> None:
    """Merge an empty paragraph at *cursor* into the following paragraph.

    Joining two empty paragraphs keeps the first one's style (``sw_GetJoinFlags``
    in ``sw/source/core/doc/docedt.cxx``), so copy the next paragraph's style first.
    """
    para = cursor.getText().createTextCursorByRange(cursor)
    para.gotoEndOfParagraph(True)
    if para.getString():
        return
    if cursor.goRight(1, True) and cursor.getString() in html_import.PARAGRAPH_BREAKS:
        following = cursor.getText().createTextCursorByRange(cursor.getEnd())
        para.setPropertyValue("ParaStyleName", following.getPropertyValue("ParaStyleName"))
        cursor.setString("")


# Table, row, and cell look properties preserved across untracked header/footer rewrites
# when the new HTML keeps the same table shape (see SwUnoPropertyMapProvider::GetTablePropertyMap,
# PROPERTY_MAP_TEXT_TABLE_ROW, and PROPERTY_MAP_TABLE_CELL in sw/source/core/unocore/unomap*.cxx).
_TABLE_LOOK_PROPS = (
    "CollapsingBorders",
    "ShadowFormat",
    "KeepTogether",
    "Split",
    "HeaderRowCount",
    "BackColor",
    "BackTransparent",
    "HoriOrient",
    "TopMargin",
    "BottomMargin",
    "LeftMargin",
    "RightMargin",
    "Width",
)
_ROW_LOOK_PROPS = ("BackColor", "BackTransparent", "SizeType", "Height", "IsSplitAllowed")
_BG_PROPS = frozenset(("BackColor", "BackTransparent"))
_BORDER_LINE_PROPS = ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
_HORI_CENTER = 2  # text::HoriOrientation::CENTER (StarWriter HTML import default is LEFT=3)
_CELL_VERT_IMPORT_DEFAULT = 2  # text::VertOrientation::CENTER (StarWriter HTML import default)
_CELL_LOOK_PROPS = (
    "BackColor",
    "BackTransparent",
    "TopBorder",
    "BottomBorder",
    "LeftBorder",
    "RightBorder",
    "TopBorderDistance",
    "BottomBorderDistance",
    "LeftBorderDistance",
    "RightBorderDistance",
    "VertOrient",
    "WritingMode",
    "IsProtected",
)


class _RowLook(NamedTuple):
    props: dict[str, Any]
    separators: tuple[Any, ...]


class _CellParaLook(NamedTuple):
    text: str
    style: str
    adjust: int


class _CellLook(NamedTuple):
    props: dict[str, Any]
    paras: tuple[_CellParaLook, ...]


class _TableLook(NamedTuple):
    name: str
    rows: int
    cols: int
    cell_names: tuple[str, ...]
    formatted: bool
    has_nested_table: bool
    has_value_or_formula: bool
    template_name: str
    table_border2: Any
    table_border_distances: Any
    props: dict[str, Any]
    is_width_relative: bool
    relative_width: int
    separators: tuple[Any, ...]
    row_looks: tuple[_RowLook, ...]
    cell_looks: dict[str, _CellLook]


def _snapshot_table_look(tbl: Any) -> _TableLook:
    """Capture visual and layout properties of *tbl* before an untracked header/footer clear deletes it."""
    rows_obj = tbl.getRows()
    row_count = int(rows_obj.getCount())
    col_count = int(tbl.getColumns().getCount())
    cell_names = tuple(tbl.getCellNames())
    row_looks: list[_RowLook] = []
    for idx in range(row_count):
        row = rows_obj.getByIndex(idx)
        row_looks.append(
            _RowLook(
                props={prop: row.getPropertyValue(prop) for prop in _ROW_LOOK_PROPS},
                separators=tuple(row.getPropertyValue("TableColumnSeparators") or ()),
            )
        )
    has_nested_table = False
    has_value_or_formula = False
    cell_looks: dict[str, _CellLook] = {}
    for cell_name in cell_names:
        cell = tbl.getCellByName(cell_name)
        if cell.getType().value in ("VALUE", "FORMULA"):
            has_value_or_formula = True
        paras: list[_CellParaLook] = []
        for el in iter_elements(cell.createEnumeration()):
            if supports_service(el, "com.sun.star.text.TextTable"):
                has_nested_table = True
            elif supports_service(el, "com.sun.star.text.Paragraph"):
                paras.append(
                    _CellParaLook(
                        text=str(el.getString()),
                        style=str(el.getPropertyValue("ParaStyleName") or ""),
                        adjust=int(el.getPropertyValue("ParaAdjust")),
                    )
                )
        cell_looks[cell_name] = _CellLook(
            props={prop: cell.getPropertyValue(prop) for prop in _CELL_LOOK_PROPS},
            paras=tuple(paras),
        )
    return _TableLook(
        name=str(tbl.getName() or ""),
        rows=row_count,
        cols=col_count,
        cell_names=cell_names,
        formatted=table_has_formatting(tbl) or _table_has_visible_border(tbl, cell_names),
        has_nested_table=has_nested_table,
        has_value_or_formula=has_value_or_formula,
        template_name=str(tbl.getPropertyValue("TableTemplateName") or ""),
        table_border2=tbl.getPropertyValue("TableBorder2"),
        table_border_distances=tbl.getPropertyValue("TableBorderDistances"),
        props={prop: tbl.getPropertyValue(prop) for prop in _TABLE_LOOK_PROPS},
        is_width_relative=bool(tbl.getPropertyValue("IsWidthRelative")),
        relative_width=int(tbl.getPropertyValue("RelativeWidth") or 0),
        separators=tuple(tbl.getPropertyValue("TableColumnSeparators") or ()),
        row_looks=tuple(row_looks),
        cell_looks=cell_looks,
    )


def _line_is_visible(line: Any) -> bool:
    """Return True when a UNO ``BorderLine2`` struct has a visible stroke."""
    return line is not None and (int(line.OuterLineWidth) > 0 or int(line.InnerLineWidth) > 0)


def _table_has_visible_border(tbl: Any, cell_names: Sequence[str]) -> bool:
    """Return True when any cell of *tbl* has a visible border line."""
    for cell_name in cell_names:
        cell = tbl.getCellByName(cell_name)
        for prop in _BORDER_LINE_PROPS:
            if _line_is_visible(cell.getPropertyValue(prop)):
                return True
    return False


def _pair_cell_paragraph_indices(new_texts: Sequence[str], old_texts: Sequence[str]) -> list[int]:
    """Map each new cell paragraph index to the old paragraph whose style and alignment it inherits.

    Trailing paragraphs whose text is unchanged keep their own look, so a line added or removed
    above them does not shift it. Every other paragraph takes the look at its position, or the
    last old one past the end.
    """
    if not old_texts:
        return []
    tail = 0
    limit = min(len(new_texts), len(old_texts))
    while tail < limit and new_texts[-1 - tail] == old_texts[-1 - tail]:
        tail += 1
    tail_start = len(new_texts) - tail
    tail_shift = len(old_texts) - len(new_texts)
    last_old = len(old_texts) - 1
    return [
        idx + tail_shift if idx >= tail_start else min(idx, last_old)
        for idx in range(len(new_texts))
    ]


def _apply_table_look(model: Any, tbl: Any, look: _TableLook) -> None:
    """Restore *look* onto a newly imported table with matching rows, columns, and cell names.

    Decides per property group so explicit HTML requests win over the old look:
    - table, row, and cell backgrounds stay when the new ``BackColor`` is not ``-1`` (a table
      colour also suppresses old row/cell fills; a row colour suppresses old fills in that row);
    - borders are restored with the old look first, then saved imported borders are overlaid last
      (all four sides of every cell when the import drew a full grid — visible left, right, and
      bottom on every cell plus visible top on the first row, as ``border='1'`` produces —
      otherwise only the visible sides so untouched sides keep their old borders; in tables
      without merged cells whose borders collapse, a requested line also replaces the old line
      on the neighbouring cell's side of the same edge);
    - width stays when the new table has ``IsWidthRelative`` true (skipping ``Width``,
      ``RelativeWidth``, and ``HoriOrient=FULL`` so a relative width is not forced full-width);
    - ``HoriOrient`` stays when ``2`` (CENTER), ``HeaderRowCount`` stays when ``> 0`` (``<thead>``),
      cell ``VertOrient`` stays when not ``2`` (HTML import default), and cell ``ParaAdjust`` stays
      when the new paragraph is neither left (0) nor start (5).
    """
    keep_new_table_bg = int(tbl.getPropertyValue("BackColor")) != -1
    keep_new_width = bool(tbl.getPropertyValue("IsWidthRelative"))
    keep_new_hori_orient = int(tbl.getPropertyValue("HoriOrient")) == _HORI_CENTER
    keep_new_header_rows = int(tbl.getPropertyValue("HeaderRowCount") or 0) > 0
    rows_obj = tbl.getRows()
    new_row_bgs = [
        int(rows_obj.getByIndex(idx).getPropertyValue("BackColor"))
        for idx in range(len(look.row_looks))
    ]
    colored_rows = {idx for idx, bg in enumerate(new_row_bgs) if bg != -1}
    cell_rows: dict[str, int] = {}
    names_by_pos: dict[tuple[int, int], str] = {}
    new_cell_bgs: dict[str, int] = {}
    new_cell_vert_orients: dict[str, int] = {}
    new_cell_borders: dict[str, dict[str, Any]] = {}
    for cell_name in look.cell_names:
        cell = tbl.getCellByName(cell_name)
        pos = writer_cell_position(cell_name)
        if pos is not None:
            cell_rows[cell_name] = pos[1]
            names_by_pos[pos] = cell_name
        new_cell_bgs[cell_name] = int(cell.getPropertyValue("BackColor"))
        new_cell_vert_orients[cell_name] = int(cell.getPropertyValue("VertOrient"))
        new_cell_borders[cell_name] = {
            prop: cell.getPropertyValue(prop) for prop in _BORDER_LINE_PROPS
        }
    # An empty imported border side is not a request to remove a line, so writing empty
    # sides on a partial edit would wipe old lines when the HTML only adds one. Write all
    # four sides only when the import drew a full grid — left, right, and bottom on every
    # cell plus top on row 0 (HTMLTable::FixFrameFormat in sw/source/filter/html/htmltab.cxx
    # stores each shared horizontal edge on the upper cell, leaving lower rows' TopBorder
    # empty for border='1'). Otherwise write only visible sides, plus an empty side whose
    # neighbour across that shared edge drew a visible line in an unmerged table with
    # CollapsingBorders: SwTabFramePainter (sw/source/core/layout/paintfrm.cxx) paints only
    # collapsing-border tables and would otherwise paint the stronger old line over the new
    # one. With separate borders each cell paints its own lines
    # (SwFrame::PaintSwFrameShadowAndBorder), so the old line stays. Merged tables skip the
    # neighbour pass because cell names do not identify which cells share an edge.
    full_border_grid = bool(look.cell_names) and all(
        _line_is_visible(sides["LeftBorder"])
        and _line_is_visible(sides["RightBorder"])
        and _line_is_visible(sides["BottomBorder"])
        and (cell_rows.get(cell_name, 0) > 0 or _line_is_visible(sides["TopBorder"]))
        for cell_name, sides in new_cell_borders.items()
    )
    unmerged = len(names_by_pos) == len(look.cell_names) == look.rows * look.cols
    redrawn_edges = (
        {
            (cell_name, side)
            for (col, row), cell_name in names_by_pos.items()
            for side, neighbour, opposite in (
                ("TopBorder", (col, row - 1), "BottomBorder"),
                ("BottomBorder", (col, row + 1), "TopBorder"),
                ("LeftBorder", (col - 1, row), "RightBorder"),
                ("RightBorder", (col + 1, row), "LeftBorder"),
            )
            if neighbour in names_by_pos
            and _line_is_visible(new_cell_borders[names_by_pos[neighbour]][opposite])
        }
        if unmerged and look.props["CollapsingBorders"]
        else set()
    )
    apply_template = bool(look.template_name)
    if apply_template:
        tbl.setPropertyValue("TableTemplateName", look.template_name)
    # Apply TableBorder2 before width and column separators: SwDoc::SetTabBorders runs
    # SwHTMLTableLayout::BordersChanged (sw/source/core/docnode/ndtbl1.cxx), which recomputes
    # and overwrites Width and TableColumnSeparators on an HTML-imported table.
    if look.table_border2 is not None:
        tbl.setPropertyValue("TableBorder2", look.table_border2)
    if look.table_border_distances is not None:
        tbl.setPropertyValue("TableBorderDistances", look.table_border_distances)
    for prop, val in look.props.items():
        if keep_new_table_bg and prop in _BG_PROPS:
            continue
        if keep_new_header_rows and prop == "HeaderRowCount":
            continue
        if prop == "HoriOrient" and (keep_new_hori_orient or (keep_new_width and val == HORI_FULL)):
            # HoriOrientation::FULL spans the full page width in SwTabFrame::Format
            # (sw/source/core/layout/tabfrm.cxx:3836), overriding a requested relative width.
            continue
        if keep_new_width and prop == "Width":
            continue
        tbl.setPropertyValue(prop, val)
    # lcl_SetSpecialProperty (sw/source/core/unocore/unotbl.cxx) resets WidthPercent to 0 on
    # Width and rejects IsWidthRelative=True while WidthPercent is 0, so write RelativeWidth last.
    if not keep_new_width and look.is_width_relative and look.relative_width:
        tbl.setPropertyValue("RelativeWidth", look.relative_width)
    if look.separators:
        set_table_column_separators(tbl, look.separators)
    else:
        for idx, row_look in enumerate(look.row_looks):
            if row_look.separators:
                set_table_column_separators(rows_obj.getByIndex(idx), row_look.separators)
    for idx, row_look in enumerate(look.row_looks):
        row = rows_obj.getByIndex(idx)
        skip_row_bg = keep_new_table_bg or idx in colored_rows
        for prop, val in row_look.props.items():
            if skip_row_bg and prop in _BG_PROPS:
                continue
            row.setPropertyValue(prop, val)
    for cell_name, cell_look in look.cell_looks.items():
        cell = tbl.getCellByName(cell_name)
        new_cell_bg = new_cell_bgs[cell_name]
        keep_new_cell_bg = new_cell_bg != -1
        in_colored_row = cell_rows.get(cell_name) in colored_rows
        skip_cell_bg = keep_new_table_bg or in_colored_row or keep_new_cell_bg
        new_vert = new_cell_vert_orients[cell_name]
        keep_new_vert = new_vert != _CELL_VERT_IMPORT_DEFAULT
        for prop, val in cell_look.props.items():
            if prop == "IsProtected":
                continue
            if skip_cell_bg and prop in _BG_PROPS:
                continue
            if keep_new_vert and prop == "VertOrient":
                continue
            cell.setPropertyValue(prop, val)
        if apply_template:
            if keep_new_cell_bg and int(cell.getPropertyValue("BackColor")) != new_cell_bg:
                cell.setPropertyValue("BackColor", new_cell_bg)
                cell.setPropertyValue("BackTransparent", False)
            elif (keep_new_table_bg or in_colored_row) and not keep_new_cell_bg and int(cell.getPropertyValue("BackColor")) != -1:
                cell.setPropertyValue("BackColor", -1)
                cell.setPropertyValue("BackTransparent", True)
            if keep_new_vert and int(cell.getPropertyValue("VertOrient")) != new_vert:
                cell.setPropertyValue("VertOrient", new_vert)
        for bprop, line in new_cell_borders[cell_name].items():
            if full_border_grid or (cell_name, bprop) in redrawn_edges or _line_is_visible(line):
                cell.setPropertyValue(bprop, line)
        new_paras = cell_paragraphs(cell)
        old_indices = _pair_cell_paragraph_indices(
            [str(p.getString()) for p in new_paras],
            [p.text for p in cell_look.paras],
        )
        for para, old_idx in zip(new_paras, old_indices):
            old_para = cell_look.paras[old_idx]
            new_adjust = para.getPropertyValue("ParaAdjust")
            requested_adjust = new_adjust not in (PARA_ADJUST_LEFT, PARA_ADJUST_START)
            if old_para.style and old_para.style != TD_PARA_STYLE and para.getPropertyValue("ParaStyleName") == TD_PARA_STYLE:
                apply_paragraph_style_preserving_direct_char(model, para, old_para.style)
            if requested_adjust:
                if para.getPropertyValue("ParaAdjust") != new_adjust:
                    para.setPropertyValue("ParaAdjust", new_adjust)
            elif para.getPropertyValue("ParaAdjust") != old_para.adjust:
                para.setPropertyValue("ParaAdjust", old_para.adjust)
        cell.setPropertyValue("IsProtected", cell_look.props["IsProtected"])


def _refuse_unpreservable_tables(looks: Sequence[_TableLook]) -> None:
    """Raise ``OBJECT_IN_REPLACE_RANGE`` for header/footer tables with nested tables or value/formula cells."""
    if not looks:
        return
    parts: list[str] = []
    for look in looks:
        reasons: list[str] = []
        if look.has_nested_table:
            reasons.append("a nested table")
        if look.has_value_or_formula:
            reasons.append("value or formula cells")
        label = f"table {look.name!r}" if look.name else "a table"
        parts.append(f"{label} ({' and '.join(reasons)})")
    raise ToolExecutionError(
        f"Cannot replace this header or footer because it contains {', '.join(parts)}, "
        "which HTML write-back would drop; nothing was changed. "
        "Use page_replace_header_footer_text to change text, also inside table cells, "
        "or table_set_cell to change number and formula cells, "
        "or pass content='' to clear the region.",
        code="OBJECT_IN_REPLACE_RANGE",
    )


def _refuse_unmatched_formatted_tables(looks: Sequence[_TableLook]) -> None:
    """Raise ``OBJECT_IN_REPLACE_RANGE`` when any formatted header/footer table cannot keep its look."""
    if not looks:
        return
    labels = ", ".join(
        f"formatted table {look.name!r}" if look.name else "formatted table"
        for look in looks
    )
    raise ToolExecutionError(
        f"Cannot replace this header or footer because it contains {labels}, whose formatting "
        "cannot be preserved when the table count or shape changes; nothing was changed. "
        "Keep the same table rows and columns in the HTML, use table_manage_structure to add or "
        "remove rows and columns, use page_replace_header_footer_text to change text while "
        "keeping the look, or pass content='' to clear the region.",
        code="OBJECT_IN_REPLACE_RANGE",
    )


def _restore_header_table_looks(
    model: Any,
    tables_obj: Any,
    old_looks: Sequence[_TableLook],
    pairs: Sequence[tuple[str, str]],
    existing_names: frozenset[str],
) -> None:
    """Restore old table looks onto matching imported tables, or refuse if a formatted table cannot match."""
    if len(pairs) != len(old_looks):
        _refuse_unmatched_formatted_tables([look for look in old_looks if look.formatted])
        return
    to_restore: list[tuple[Any, _TableLook]] = []
    unmatched_formatted: list[_TableLook] = []
    for (new_name, _old_name), old_look in zip(pairs, old_looks):
        new_tbl = tables_obj.getByName(new_name)
        same_shape = (
            int(new_tbl.getRows().getCount()) == old_look.rows
            and int(new_tbl.getColumns().getCount()) == old_look.cols
            and tuple(new_tbl.getCellNames()) == old_look.cell_names
        )
        if same_shape:
            to_restore.append((new_tbl, old_look))
        elif old_look.formatted:
            unmatched_formatted.append(old_look)
    _refuse_unmatched_formatted_tables(unmatched_formatted)
    for new_tbl, old_look in to_restore:
        _apply_table_look(model, new_tbl, old_look)
    html_import.restore_table_names(tables_obj, pairs, existing_names)


def replace_xtext_with_html(
    text_obj: Any, html: str, *, model: Any
) -> write_report.WriteReport:
    """Clear *text_obj* and import *html* via the shared StarWriter path.

    Field spans from ``document_to_content`` / ``xtext_to_content`` are
    restored as live fields after import. *model* is the owning document
    (needed to create fields, enter the undo context, and find placeholders).

    data-lo-style and data-lo-para are stripped before the import and applied
    afterwards, the same way as a ``full_document`` write.
    Returns the WriteReport for this import.

    Watermarks, frames and drawing shapes that *html* cannot hold stay in the region. When one
    would be lost, the write is undone and raises ``OBJECT_IN_REPLACE_RANGE``. Blank *html*
    clears them too and names them in ``WriteReport.removed_shapes``.

    With Track Changes off, each table whose row/column shape matches the old table at the same
    position keeps its old look per property group while honouring new HTML requests for
    backgrounds, visible borders, relative ``%`` widths, table centring, non-left cell alignment,
    top/bottom cell ``valign``, and repeating ``<thead>`` headers. Tables with a nested table or
    value/formula cells are refused before clearing, and changing the count or shape of a
    formatted or visibly bordered table (except on blank *html*) is undone and raises
    ``OBJECT_IN_REPLACE_RANGE``.

    The clear and import are protected by a document undo context: any
    failure rolls back to the previous state, preserving graphics and fields.
    """
    recording = record_changes.is_recording_changes(model)
    clearing = not html.strip()
    uncarried = _uncarried_shapes(model, text_obj)
    # LibreOffice 26.8 crashes or hangs when a content control, in-content metadata or a metadata
    # field is cleared around a kept shape while anything still holds its UNO object, which Python
    # can do until its next garbage collection. So refuse before anything is touched. The refusal can go
    # once test_header_rewrite_refuses_control_or_metadata_beside_a_shape_uno, which holds those
    # objects, survives the write without it.
    if uncarried and not clearing and any(
        obj.kind in ("content_control", "metadata")
        for obj in inventory_range_objects(model, text_obj, check_sections=False, recurse_tables=True)
    ):
        raise ToolExecutionError(
            "This write cannot keep %s, because the region also holds a content control or "
            "metadata field. Nothing was changed. To change only text, use page_replace_header_footer_text."
            % ", ".join(repr(name) for _shape, name in uncarried),
            code="OBJECT_IN_REPLACE_RANGE",
        )
    old_anchors = [_shape_anchor(text_obj, shape) for shape, _name in uncarried]
    old_paragraphs = [anchor.para for anchor in old_anchors]
    saved_controls = [] if recording or clearing else _snapshot_content_controls(text_obj)
    saved_flat_fields = None if recording or clearing else field_restore.snapshot_flattened_fields(text_obj)
    old_trailing_chars: tuple[tuple[str, Any], ...] = ()
    if not recording:
        trailing = html_import.empty_paragraph_after_table(text_obj)
        if trailing is not None:
            old_trailing_chars = field_restore.direct_char_values(trailing)
    saved_bms = bookmarks_in_range(text_obj)
    extend_bms = recorded_range_bookmarks(model, text_obj, full_text=text_obj) if recording else []
    replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bms)
    struck_bm_names = struck_bookmark_names(saved_bms, extend_bms) if recording else frozenset()
    html, region_images = image_placeholders.capture_region_images(model, text_obj, html)
    html = html_import_styles.normalize_character_references(html)
    prepped = html_import.prep_import_html(
        html,
        model,
        blocks=True,
        math=False,
        replaced_bookmarks=replaced_bm_names,
        struck_bookmarks=struck_bm_names,
    )
    extracted = prepped.extracted
    auto_list_rules = html_import_styles.collect_auto_list_rules(
        model, text_obj, prepped.block_html, extracted=extracted
    )
    prepared = html_import.ensure_html_linebreaks(prepped.html)
    # data-lo-para on inline tags and on blocks inside tables is stripped, never applied.
    report = write_report.WriteReport(
        unapplied_para=html_import_styles.declared_para_names(extracted.skipped_para),
        style_tokens=list(dict.fromkeys(r.style for r in extracted.records if r.style)),
        list_style_tokens=list(dict.fromkeys(r.list_style for r in extracted.records if r.list_style)),
        duplicate_bookmarks=prepped.bookmarks.dropped_duplicates,
        dropped_datetimes=prepped.dropped_datetimes,
    )
    title = next_agent_edit_undo_title()
    has_table = "<table" in prepared.lower()
    old_table_looks = (
        [
            _snapshot_table_look(el)
            for el in iter_elements(text_obj.createEnumeration())
            if supports_service(el, "com.sun.star.text.TextTable")
        ]
        if not recording and not clearing
        else []
    )
    _refuse_unpreservable_tables(
        [look for look in old_table_looks if look.has_nested_table or look.has_value_or_formula]
    )
    if old_table_looks and not has_table:
        _refuse_unmatched_formatted_tables([look for look in old_table_looks if look.formatted])

    def mutate() -> None:
        hosts = host_para_props.host_paragraphs_from_elements(iter_elements(text_obj.createEnumeration()))
        old_table_names = (
            [look.name for look in old_table_looks]
            if not recording
            else html_import.range_table_names(text_obj)
        ) if has_table else []
        cursor, leftover, old_style, guard = _clear_region(
            model, text_obj, reset_style=bool(prepared.strip()), keep_shapes=bool(uncarried and not clearing)
        )
        if not recording and replaced_bm_names:
            dispose_bookmarks(model, replaced_bm_names)
        tables_before = html_import.table_count(model) if has_table else None
        tables_obj = model.getTextTables() if old_table_names else None
        existing_table_names: frozenset[str] = (
            frozenset(tables_obj.getElementNames()) if tables_obj is not None else frozenset()
        )
        # _clear_region leaves the cursor at the start of the region, so there is no anchor before it.
        stamp_source, stamped, _imported_end, missing_pictures = html_import.import_at_unstyled_target(
            model, text_obj, cursor, prepared, None, post_walk=True
        )
        report.missing_pictures.extend(missing_pictures)
        if guard is not None:
            _drop_guard_paragraph(model, text_obj, guard)
        if tables_before is not None:
            tables_after = html_import.table_count(model)
            html_import.raise_if_no_table_added(
                tables_after - tables_before if tables_after is not None else None
            )
        pairs: list[tuple[str, str]] = []
        if tables_obj is not None:
            pairs = html_import.imported_table_pairs(text_obj, old_table_names, existing_table_names)
            if recording:
                html_import.restore_struck_cell_styles(model, tables_obj, pairs, existing_table_names)
        if has_table:
            with record_changes.record_changes(model, False):
                html_import.drop_empty_paragraph_before_table(text_obj, text_obj.getStart())
        html_import.clear_html_paragraph_space(
            model, text_obj, text_obj.getStart(), leftover, extracted.records, frozenset()
        )
        if stamped:
            html_import.clear_stamped_style_attrs(model, text_obj, text_obj.getStart(), leftover, stamp_source, stamped)
        if extracted.has_block_attrs():
            # While recording, *leftover* bounds the walk before the struck old paragraphs so
            # untracked styling cannot overrun onto them if StarWriter emits fewer blocks than slots.
            report.unapplied_para.extend(html_import_styles.apply_block_lo_styles(
                model,
                text_obj,
                text_obj.getStart(),
                extracted.records,
                end=leftover,
                auto_list_rules=auto_list_rules,
                misses_out=report.style_misses,
            ))
        # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
        placed = html_import.finish_html_import(
            model,
            text_obj,
            prepped.ruby_spans,
            prepped.nonce,
            end=leftover,
            marked_empty=prepped.marked_empty,
            marked_tabs=prepped.marked_tabs,
            marked_astral=prepped.marked_astral,
            marked_dropped_css=prepped.marked_dropped_css,
            marked_fields=prepped.marked_fields,
            bookmark_ranges=prepped.bookmarks.ranges,
            normalize_nbsp="\xa0" in prepared,
        )
        report.unplaced_bookmarks.extend(placed.unplaced)
        # Cell fields and controls are matched by table position and cell name, so an
        # added or removed table would put them in the wrong table. Restore them only
        # when the import added one table per replaced table.
        tables = (
            [
                el for el in iter_elements(text_obj.createEnumeration())
                if supports_service(el, "com.sun.star.text.TextTable")
            ]
            if pairs
            else []
        )
        if saved_flat_fields is not None:
            report.restored_flat_fields = field_restore.restore_snapshot_flattened_fields(
                model, text_obj, saved_flat_fields, tables,
            )
        if saved_controls:
            report.unplaced_controls = _restore_content_controls(
                model, text_obj, saved_controls, tables,
            )
        if tables_obj is not None and not recording and old_table_looks:
            # Run after finish_html_import so cell paragraph pairing compares the final text:
            # tabs, fields, and empty paragraphs hold import tokens until finish_html_import.
            _restore_header_table_looks(model, tables_obj, old_table_looks, pairs, existing_table_names)
        # leftover is set while recording: the replaced table is still in the text as a
        # tracked deletion, and Reject All must bring back its margin.
        html_import.clear_html_table_cell_paragraph_space(
            model,
            _elements_before_leftover(text_obj, leftover) if leftover is not None
            else iter_elements(text_obj.createEnumeration()),
        )
        if leftover is not None:
            struck_first: Any = None
            if extend_bms and prepared.strip():
                struck_first = text_obj.createTextCursorByRange(leftover.getStart())
                if not struck_first.gotoNextParagraph(False):
                    struck_first = None
            if host_para_props.hosts_have_props(hosts) and prepared.strip():
                # Bound the restore before *leftover* (and before drop_leftover_paragraph merges
                # forward after a trailing table) so struck old paragraphs are never included.
                host_para_props.restore_host_para_props(
                    model,
                    _elements_before_leftover(text_obj, leftover),
                    hosts,
                    prepped.block_html,
                    stamped={},
                    first_host_kept=False,
                )
            # merge_forward_after_table=True is right even without a table: empty content
            # merges the fresh paragraph into the struck text.
            with record_changes.record_changes(model, False):
                html_import.drop_leftover_paragraph(leftover, merge_forward_after_table=True)
            if extend_bms and prepared.strip():
                extend_recorded_bookmarks(
                    model,
                    text_obj,
                    extend_bms,
                    None,
                    leftover,
                    markers=placed.markers,
                    block=True,
                    before_struck=struck_first,
                )

        # Issue #1424: HTML import can leave a trailing empty paragraph.
        # If there is more than one paragraph and the last one is entirely empty, remove it.
        try:
            enum = text_obj.createEnumeration()
            prev: Any = None
            last: Any = None
            count = 0
            for elem in iter_elements(enum):
                prev = last
                last = elem
                count += 1
            # A Writer text must not end with a table; keep the trailing paragraph when prev is one.
            if count > 1 and last is not None and not supports_service(prev, "com.sun.star.text.TextTable"):
                if not last.getString():
                    # A kept shape anchored here moves to the previous paragraph; imported pictures are inline.
                    # When two empty paragraphs are the whole text, deleting the break between them
                    # also deletes the frames anchored to them (IsSelectFrameAnchoredAtPara,
                    # sw/source/core/undo/undobj.cxx), such as the frame StarWriter puts around
                    # <table align='left'> or 'right' (sw/source/filter/html/htmltab.cxx).
                    if (
                        not html_import.paragraph_has_non_text_portion(last, ignore_at_char_frames=bool(uncarried))
                        and not (
                            count == 2
                            and (anchors_paragraph_objects(prev) or anchors_paragraph_objects(last))
                            and paragraph_cursor(text_obj, prev).isCollapsed()
                        )
                    ):
                        # To actually remove the trailing break, select from the end of the previous paragraph
                        # to the end of the document, and set String to empty.
                        # Joining an empty 7pt paragraph onto a trailing empty 12pt paragraph keeps
                        # the trailing size, so the previous paragraph's direct Char* are saved first.
                        kept_empty_chars = (
                            field_restore.direct_char_values(prev) if not prev.getString() else ()
                        )
                        c = text_obj.createTextCursorByRange(prev)
                        c.gotoEndOfParagraph(False)
                        c.gotoRange(last.getEnd(), True)
                        c.setString("")
                        if kept_empty_chars:
                            survivor = None
                            for elem in iter_elements(text_obj.createEnumeration()):
                                survivor = elem
                            if (
                                survivor is not None
                                and supports_service(survivor, "com.sun.star.text.Paragraph")
                                and not survivor.getString()
                            ):
                                set_para_props(survivor, dict(kept_empty_chars))
            else:
                if old_style:
                    html_import.restore_trailing_table_para_style(text_obj, old_style)
                if old_trailing_chars:
                    last_el = html_import.empty_paragraph_after_table(text_obj)
                    if last_el is not None:
                        set_para_props(last_el, dict(old_trailing_chars))
        except Exception as e:
            reraise_if_disposed(e)
            log.debug("Failed to inspect trailing paragraph: %s", e)
        if leftover is None and host_para_props.hosts_have_props(hosts) and prepared.strip():
            # Run after trailing-empty-paragraph cleanup so element counts match hosts.
            host_para_props.restore_host_para_props(
                model,
                iter_elements(text_obj.createEnumeration()),
                hosts,
                prepped.block_html,
                stamped={},
                first_host_kept=False,
            )
        # Restore last, after trailing-paragraph cleanup: the inline copy's Frame portion
        # is what keeps a logo-only last paragraph from being removed above.
        image_placeholders.restore_region_images(model, region_images)
        lost = _lost_shape_names(model, text_obj, uncarried)
        if clearing:
            report.removed_shapes = lost
        elif lost:
            # Refuse rather than lose a watermark or frame the caller was never shown. Moving the
            # shape to the new text is no way out: SwXFrame::attach rejects inline frames
            # (sw/source/core/unocore/unoframe.cxx), a drawing shape's move is not in the undo
            # history, and Reject All would delete the shape with the new text.
            cause = (
                "Track Changes is recording, and accepting the rewrite would delete the old text at the "
                "anchor (the region has more than one paragraph or a table, or the anchor is inside the "
                "text), or the anchor is as a character"
                if recording
                else "the anchor is as a character, inside a table cell, or between form fields"
            )
            raise ToolExecutionError(
                "This write would delete %s, which the HTML does not hold: %s. Nothing was changed. "
                "To change only text, use page_replace_header_footer_text. "
                "content='' would also remove every shape in the region." % (", ".join(repr(name) for name in lost), cause),
                code="OBJECT_IN_REPLACE_RANGE",
            )

    with UndoStepOrRollback(model, title, what="this header or footer rewrite"):
        with TablesKeptApart(model, html):
            mutate()
        # Compared here because TablesKeptApart adds paragraphs between tables when it exits.
        if not clearing and not recording and uncarried:
            _restore_kept_shape_anchors(
                model,
                text_obj,
                [(shape, name, old) for (shape, name), old in zip(uncarried, old_anchors)],
            )
        if not clearing:
            report.moved_shapes = _moved_shapes(
                text_obj,
                [(shape, name, old) for (shape, name), old in zip(uncarried, old_paragraphs)],
            )
    return report
