# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Replace a Writer text range with block HTML, recorded or not.

``block_range_replace_flags`` snapshots the range before the caller clears it;
``import_block_range_replace`` imports the block content, chooses the recorded
deletion shape, restores struck paragraphs and the host paragraphs' direct
properties, and rejoins a partial range's tail. ``insert_into_empty_paragraph``
and ``lo_style_for_replaced_range`` are shared with ``html_insert``.

The StarWriter import engine and the tail paragraph's ``paragraph_format`` /
``restore_paragraph_format`` live in ``html_import``; the host-paragraph
snapshot and restore live in ``host_para_props``. LibrePy ships this module
because ``html_insert`` imports it.
"""

from __future__ import annotations

import html as html_mod
import itertools
import logging
import re
from typing import Any, Collection, NamedTuple, Sequence

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.text_helpers import (
    anchors_paragraph_objects,
    char_value_compares_by_identity,
    clear_range_keeping_para_objects,
    enumerable_range,
    ElementAnchor,
    imported_span,
    insert_start_anchor,
    insert_start_from_anchor,
    iter_elements,
    iter_portions,
    language_at_start,
    paragraph_at,
    reset_direct_char_formatting,
    uniform_font,
)
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service
from . import (
    field_restore,
    host_para_props,
    html_export,
    html_import,
    html_import_styles,
    record_changes,
    write_report,
    xhtml_style_postprocess,
)
from .bookmark_restore import (
    RecordedRangeBookmark,
    bookmarks_in_range,
    dispose_bookmarks,
    extend_recorded_bookmarks,
    recorded_range_bookmarks,
    restore_omitted_replaced_bookmarks,
    struck_bookmark_names,
)
from .edit_locks import FORM_FIELD_PORTIONS, range_paragraph_edges, sections_at
from .record_changes import deletion_author_or_noop, strike_keeping_comments

log = logging.getLogger("writeragent.writer")


def content_ends_with_table(content: str) -> bool:
    """True when *content* ends with ``</table>`` (ignoring wrapper close tags, comments, and whitespace)."""
    return bool(
        re.search(
            r"</table>(?:\s|<!--(?:(?!-->)[\s\S])*-->|</(?:div|body|html|section|article|main|aside)>)*$",
            content,
            re.IGNORECASE,
        )
    )


def _direct_list_tag(cursor: Any) -> str | None:
    """``"ol"`` or ``"ul"`` when *cursor*'s paragraph is in a list set directly on it, else None."""
    para = next(iter_elements(cursor.createEnumeration()), None)
    if (
        para is None
        or not para.getPropertyValue("NumberingIsNumber")
        or para.getPropertyState("NumberingStyleName").value != "DIRECT_VALUE"
    ):
        return None
    return "ol" if para.getPropertyValue("ListLabelString") else "ul"


def _rejoin_first_list(
    model: Any,
    elems: Sequence[Any],
    records: Sequence[html_import_styles.BlockRecord],
    explicit_auto_rules: Collection[str],
) -> None:
    """Put later items of a kept-layout list back onto the first item's list rule and ``ListId``.

    ``SwHTMLParser::NewNumberBulletListItem`` (``sw/source/filter/html/htmlnumreader.cxx``)
    gives every item after the first a fresh automatic numbering rule shared by the whole
    list (including nested levels). Setting ``ListId`` and ``NumberingStyleName`` together
    keeps the imported ``NumberingLevel``. An item whose ``data-lo-list-id`` names another
    list stays in that list, and an item keeps its imported rule when the first item's rule
    would turn its bullet into a number or its number into a bullet.

    A table-cell read omits ``data-lo-list-level``, so the import counts nested levels from 0.
    The first item keeps the level it already had; later items that also have no level token
    are shifted by that same amount, including an item put back on its imported rule.
    """
    if len(elems) < 2 or not supports_service(elems[0], "com.sun.star.text.Paragraph"):
        return
    list_id, num_style = elems[0].getPropertyValues(("ListId", "NumberingStyleName"))
    if not list_id or not num_style:
        return
    # Import counts from 0 when the read carried no data-lo-list-level; the first item kept its document level.
    base = int(elems[0].getPropertyValue("NumberingLevel") or 0) if records and records[0].list_level is None else 0
    # records[idx] aligns with elems[idx] while every preceding element is a paragraph
    # (records omit tables and drop empty blocks the same way StarWriter import does).
    auto_rule = ""
    start_idx = 0
    for idx, el in enumerate(elems[1:], start=1):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            return
        asked_id = records[idx].list_id if idx < len(records) else None
        if asked_id and asked_id != list_id:
            continue
        auto_rule = el.getPropertyValue("NumberingStyleName")
        start_idx = idx
        break
    if (
        not auto_rule
        or auto_rule == num_style
        or auto_rule in explicit_auto_rules
        or auto_rule in html_export.named_list_styles(model)
    ):
        return
    names = ("ListId", "NumberingStyleName")
    with record_changes.record_changes(model, False):
        for idx, el in enumerate(elems[start_idx:], start=start_idx):
            if not supports_service(el, "com.sun.star.text.Paragraph"):
                break
            asked_id = records[idx].list_id if idx < len(records) else None
            if asked_id and asked_id != list_id:
                continue
            if el.getPropertyValue("NumberingStyleName") != auto_rule:
                break
            imported = el.getPropertyValues(names)
            numbered = bool(el.getPropertyValue("ListLabelString"))
            el.setPropertyValues(names, (list_id, num_style))
            if bool(el.getPropertyValue("ListLabelString")) != numbered:
                el.setPropertyValues(names, imported)
            if base and (idx >= len(records) or records[idx].list_level is None):
                el.setPropertyValue("NumberingLevel", int(el.getPropertyValue("NumberingLevel") or 0) + base)


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _visible_html_block_text(html: str) -> str:
    """Visible text of one HTML block, keeping edge spaces and folding NBSP to a space.

    Search stripping drops those edge spaces, and a checkbox paragraph's read writes
    the blank after the field as NBSP, so write-back has to restore the same run.
    """
    text = html_mod.unescape(_HTML_TAG_RE.sub("", html)).replace("\xa0", " ")
    return text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _form_field_visible_offsets(para: Any) -> list[int]:
    """Visible-text offsets of each checkbox or drop-down in *para* (``getString`` omits those fields)."""
    offsets: list[int] = []
    visible = 0
    for portion, kind in iter_portions(para.createEnumeration()):
        if kind == "TextFieldStartEnd":
            offsets.append(visible)
        elif kind == "Text":
            visible += len(portion.getString() or "")
    return offsets


def _cursor_at_visible_offset(para: Any, vis: int, *, after_field: bool) -> Any:
    """Collapsed cursor at visible offset *vis* in *para*.

    A field at that offset sits before the following text. *after_field* places the
    cursor after such a field so a gap that starts there does not cover it; otherwise
    the cursor stays before the field so a gap that ends there does not cover it.
    """
    text = para.getText()
    cursor = text.createTextCursorByRange(para.getStart())
    seen = 0
    for portion, kind in iter_portions(para.createEnumeration()):
        if kind == "TextFieldStartEnd":
            if seen == vis:
                cursor.gotoRange(portion.getEnd() if after_field else portion.getStart(), False)
                return cursor
            cursor.gotoRange(portion.getEnd(), False)
            continue
        chunk = portion.getString() or "" if kind == "Text" else ""
        if kind != "Text":
            cursor.gotoRange(portion.getEnd(), False)
            continue
        if seen + len(chunk) >= vis:
            cursor.gotoRange(portion.getStart(), False)
            cursor.goRight(vis - seen, False)
            return cursor
        seen += len(chunk)
        cursor.gotoRange(portion.getEnd(), False)
    cursor.gotoRange(para.getEnd(), False)
    return cursor


def _paragraph_holding_range(text_obj: Any, found: Any) -> Any | None:
    """Paragraph that holds *found*, including a checkbox or drop-down before the match.

    ``paragraph_at`` enumerates from the match start to the paragraph end, so a field
    before that start is missing from the portions.
    """
    cursor = text_obj.createTextCursorByRange(found.getStart())
    cursor.gotoStartOfParagraph(False)
    cursor.gotoEndOfParagraph(True)
    return next(iter_elements(cursor.createEnumeration()), None)


def rewrite_form_field_paragraph_block(
    model: Any,
    found: Any,
    *,
    old_html: str,
    content: str,
) -> bool:
    """Rewrite a checkbox paragraph from a one-block HTML read without deleting the field.

    ``get_content`` drops the checkbox, so the HTML is the paragraph's visible text.
    Search cannot see across the field, and a range that covers it is refused, so the
    write puts the new visible text back into the gaps around each kept checkbox or
    drop-down. Returns True when this path wrote the paragraph.
    """
    if record_changes.is_recording_changes(model):
        return False
    text_obj = found.getText()
    para = _paragraph_holding_range(text_obj, found)
    if para is None:
        return False
    fields = _form_field_visible_offsets(para)
    if not fields:
        return False
    extracted = html_import_styles.extract_block_lo_styles(content)
    if extracted.records and len(extracted.records) != 1:
        return False
    old_vis = _visible_html_block_text(old_html)
    new_vis = _visible_html_block_text(content)
    if "\n" in old_vis or "\n" in new_vis:
        return False
    para_vis = (para.getString() or "").replace("\xa0", " ")
    if old_vis != para_vis:
        return False
    cuts = [0, *fields, len(para_vis)]
    new_cuts = [0]
    for off in fields:
        new_cuts.append(min(off, len(new_vis)))
    new_cuts.append(len(new_vis))
    with record_changes.record_changes(model, False):
        for idx in range(len(cuts) - 2, -1, -1):
            old_gap = para_vis[cuts[idx] : cuts[idx + 1]]
            new_gap = new_vis[new_cuts[idx] : new_cuts[idx + 1]]
            # An unchanged non-empty gap is still written so this replace has its own undo step.
            if not old_gap and not new_gap:
                continue
            start = _cursor_at_visible_offset(para, cuts[idx], after_field=idx > 0)
            end = _cursor_at_visible_offset(para, cuts[idx + 1], after_field=False)
            span = text_obj.createTextCursorByRange(start.getStart())
            span.gotoRange(end.getStart(), True)
            span.setString(new_gap)
        token = extracted.records[0].style if extracted.records else None
        if token:
            host = str(para.getPropertyValue("ParaStyleName") or "")
            if token not in (host, xhtml_style_postprocess.compact_lo_style_name(host)):
                fam = model.getStyleFamilies().getByName("ParagraphStyles")
                resolved, _miss = html_import_styles.resolve_paragraph_style_token(
                    fam, token, tuple(fam.getElementNames())
                )
                para.setPropertyValue("ParaStyleName", resolved)
    return True


def _host_styles(rng: Any) -> list[html_import_styles.HostStyle | None]:
    """Style of each paragraph *rng* covers, for new blocks that name none; None for a heading.

    ``get_content`` gives a heading an ``<h1>``-``<h6>`` tag, so a ``<p>`` in its place asks for body text.
    Tables are left out, as they are from the new content's blocks.
    """
    return [
        html_import_styles.HostStyle(el.getPropertyValue("ParaStyleName"), bool(el.getPropertyValue("ListId")))
        if el.getPropertyValue("OutlineLevel") == 0
        else None
        for el in iter_elements(enumerable_range(rng).createEnumeration())
        if supports_service(el, "com.sun.star.text.Paragraph")
    ]


def _elements_from(text_obj: Any, anchor: Any, end: Any) -> list[Any]:
    """Top-level elements of *text_obj* from *anchor*'s paragraph or element (or text start) through *end*.

    Without an anchor, ``text_obj.getStart()`` steps past leading tables
    (``SwXTextCursor::gotoStart``, ``sw/source/core/unocore/unoobj.cxx``) and a body cursor cannot
    start inside a table (``SwXBodyText::createXTextCursorByRangeImpl``,
    ``sw/source/core/unocore/unotext.cxx``), so leading tables are collected from *text_obj*'s own
    enumeration before creating the selection cursor at the first paragraph. When *end* sits at or
    before that paragraph's start after leading tables, return only those tables, matching
    ``SwXParagraphEnumerationImpl::IgnoreLastElement`` (``sw/source/core/unocore/unoobj2.cxx``)
    for table-only content.
    """
    lead: list[Any] = []
    if anchor is None or isinstance(anchor, ElementAnchor):
        # An ElementAnchor is the same walk, begun at its element instead of the first one.
        index = 0 if anchor is None else anchor.index
        first: Any = None
        for el in itertools.islice(iter_elements(text_obj.createEnumeration()), index, None):
            if supports_service(el, "com.sun.star.text.Paragraph"):
                first = el
                break
            lead.append(el)
        if first is None or (lead and text_obj.compareRegionStarts(first.getStart(), end) != 1):
            return lead
        start = first.getStart()
    else:
        start = anchor.getStart()
    span = text_obj.createTextCursorByRange(start)
    span.gotoRange(end, True)
    return [*lead, *iter_elements(span.createEnumeration())]


def elements_before_import(text_obj: Any, anchor: Any, cursor: Any) -> int:
    """Count old elements the span walk passes before the first imported one; call before importing at *cursor*.

    Every table preceding *cursor*'s start is old. When *anchor* sits at its paragraph's end, the
    import opens the next paragraph so *anchor*'s paragraph is also old; a mid-paragraph anchor's
    paragraph is the partial write's first imported element and is kept in the span.
    """
    tables = sum(
        1
        for el in _elements_from(text_obj, anchor, cursor.getStart())
        if not supports_service(el, "com.sun.star.text.Paragraph")
    )
    return tables + int(anchor is not None and anchor.isEndOfParagraph())


def elements_in_span(text_obj: Any, anchor: Any, cursor: Any, *, skip: int) -> list[Any]:
    """Top-level elements the import added between *anchor* (or *text_obj* start) and *cursor*'s end.

    *skip* comes from ``elements_before_import`` before the import so old paragraphs and tables
    before the insert point are dropped while newly imported leading tables remain in the span.
    """
    return _elements_from(text_obj, anchor, cursor.getEnd())[skip:]


def _direct_uniform_font(rng: Any) -> dict[str, Any]:
    """Direct-only subset of ``uniform_font(rng)`` so style-inherited fonts are not stamped."""
    para = next(iter_elements(rng.createEnumeration()), None)
    sources = (para, rng) if para is not None else (rng,)
    return {
        name: value
        for name, value in uniform_font(rng).items()
        if any(src.getPropertyState(name).value == "DIRECT_VALUE" for src in sources)
    }


def _range_paragraphs(rng: Any) -> list[Any]:
    """Return paragraphs of *rng* in order, skipping text tables.

    Enumerates through ``enumerable_range`` so a range inside a table cell yields the cell's
    paragraphs rather than the outer table.
    """
    return [
        el
        for el in iter_elements(enumerable_range(rng).createEnumeration())
        if not supports_service(el, "com.sun.star.text.TextTable")
    ]


def _apply_char_items(cursor: Any, char_items: Sequence[tuple[str, Any]]) -> None:
    """Write ``Char*`` property pairs onto *cursor*, falling back per item on error."""
    names = tuple(n for n, _val in char_items)
    values = tuple(v for _name, v in char_items)
    try:
        cursor.setPropertyValues(names, values)
    except Exception as exc:
        reraise_if_disposed(exc)
        for name, value in char_items:
            try:
                cursor.setPropertyValue(name, value)
            except Exception as item_exc:
                reraise_if_disposed(item_exc)
                log.debug("restore char prop %s failed", name, exc_info=True)


def _snapshot_struck_paragraphs(
    text_obj: Any,
    rng: Any,
    *,
    skip_first: bool = False,
    first_fmt: dict[str, Any] | None = None,
) -> tuple[tuple[Any, dict[str, Any]], ...]:
    """Snapshot ``(SwXParagraph, fmt)`` pairs for struck paragraphs that ``lcl_CopyStyle`` will overwrite."""
    paras = _range_paragraphs(rng)
    if skip_first:
        paras = paras[1:]
    if not paras:
        return ()
    return tuple(
        (
            p,
            first_fmt
            if idx == 0 and first_fmt is not None
            else html_import.paragraph_format(text_obj.createTextCursorByRange(p.getStart())),
        )
        for idx, p in enumerate(paras)
    )


def _restore_struck_paragraphs(
    model: Any,
    text_obj: Any,
    struck: Any,
    snapshots: Sequence[tuple[Any, dict[str, Any]]],
    *,
    skip_first: bool = False,
) -> None:
    """Restore each surviving struck paragraph's style, direct properties, numbering, and lost ``Char*``.

    When a recorded deletion starts inside a paragraph and crosses at least one
    paragraph break, ``DocumentRedlineManager::AppendRedline`` invokes
    ``lcl_CopyStyle`` (tdf#119571, ``sw/source/core/doc/DocumentRedlineManager.cxx``)
    on every subsequent non-table paragraph in the deleted range. An in-session
    Reject undoes the copy from the redline's extra data, whereas a saved file
    stores the copied attributes. ``lcl_CopyStyle`` drops whole-node ``Char*``
    attributes via ``SetTextFormatColl`` only when the struck paragraph's style
    differs from the source paragraph's, and
    ``_set_para_style_preserving_direct_char`` keeps only what is on the node
    now, so the ``Char*`` values captured before the delete are written back
    here only where the node lost them. On non-empty paragraphs they are applied
    only onto portions without their own value for that property, so inline
    overrides such as a single coloured word survive.

    Runs untracked (``record_changes(model, False)``) so restoring the struck
    paragraphs does not add a Format redline over the Delete redline. Matches
    each snapshot back to the surviving post-clear paragraphs by paragraph start
    position (skipping any snapshot whose ``SwTextNode`` was physically removed
    by ``PreAppendDeleteRedline``'s Insert case, where ``SwXParagraph::hasElements``
    in ``sw/source/core/unocore/unoparagraph.cxx:1253-1256`` returns False) so
    disappearing pending insertions never shift later formats onto the wrong
    paragraph.
    """
    if not snapshots:
        return
    live_paras = _range_paragraphs(struck)
    if skip_first:
        live_paras = live_paras[1:]
    if not live_paras:
        return
    live_starts = [p.getStart() for p in live_paras]
    pairs: list[tuple[Any, dict[str, Any]]] = []
    live_idx = 0
    for orig_para, fmt in snapshots:
        if not orig_para.hasElements():
            continue
        orig_start = orig_para.getStart()
        while live_idx < len(live_paras):
            cmp = text_obj.compareRegionStarts(orig_start, live_starts[live_idx])
            if cmp == 0:
                pairs.append((live_paras[live_idx], fmt))
                live_idx += 1
                break
            if cmp > 0:
                break
            live_idx += 1
    if not pairs:
        return
    with record_changes.record_changes(model, False):
        for para, fmt in pairs:
            html_import.restore_paragraph_format(model, text_obj.createTextCursorByRange(para.getStart()), fmt)
            para_val = {
                n: cur
                for n, v in fmt.items()
                if n.startswith("Char") and (cur := para.getPropertyValue(n)) != v
            }
            if not para_val:
                continue
            char_items = [(n, fmt[n]) for n in para_val]
            if not para.getString():
                _apply_char_items(text_obj.createTextCursorByRange(para), char_items)
                continue
            for portion in iter_elements(para.createEnumeration()):
                if not portion.getString():
                    continue
                # Object-valued reads (char_value_compares_by_identity) are skipped,
                # so theme colours are left off portions rather than reset to automatic.
                portion_items = [
                    (n, v) for n, v in char_items
                    if not char_value_compares_by_identity(n, para_val[n])
                    and portion.getPropertyValue(n) == para_val[n]
                ]
                if portion_items:
                    _apply_char_items(text_obj.createTextCursorByRange(portion), portion_items)


def _deletion_shape(
    model: Any,
    text_obj: Any,
    rng: Any,
    *,
    ends_with_table: bool = False,
    prefer_following: bool = False,
) -> tuple[str, Any, bool]:
    """Choose ``('previous' | 'following' | 'text', doomed_range, import_first)`` for a recorded whole-paragraph deletion.

    *import_first* opens the import at the predecessor's end, before the struck break (the
    kept-comment and form-field layout). A kept comment splits the strike
    (``strike_keeping_comments``), so under ``"following"`` the piece that strikes the paragraph's
    own break starts mid-paragraph. ``DocumentRedlineManager::AppendRedline`` (tdf#119571,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``) then copies the struck paragraph's style and
    direct paragraph attributes onto the live follower via ``lcl_CopyStyle``, and on Accept
    ``sw_GetJoinFlags`` (``sw/source/core/doc/docedt.cxx``) keeps the struck node for the joined
    text. Struck text with a comment therefore takes ``"previous"`` even when *prefer_following*
    is set, and otherwise takes ``"text"``; it never takes ``"previous"`` with *ends_with_table*,
    because the leftover paragraph after the table would merge forward over the struck break and
    Reject All would join the predecessor onto the struck paragraph.

    Plain ``"previous"`` is also blocked when the predecessor anchors an ``AT_PARAGRAPH`` object
    or *prefer_following* is set (a range bookmark). When that predecessor ends in the recording
    author's own uncommented pending insertion (``record_changes.follows_own_insertion``),
    ``"following"`` and ``"text"`` would open the new paragraph at this paragraph's start, where
    ``PreAppendInsertRedline`` joins it across the untracked break and Reject All deletes the
    break. That case still returns ``"previous"`` with *import_first*, so the break and the
    predecessor's objects survive Reject All and an ODT reload.
    """
    has_comments = bool(record_changes.comment_portions(rng))
    if not ends_with_table:
        prev = text_obj.createTextCursorByRange(rng.getStart())
        if prev.goLeft(1, True) and prev.getString() in html_import.PARAGRAPH_BREAKS:
            # SwRangeRedline::HasValidRange (sw/source/core/doc/docredln.cxx) rejects a deletion whose ends lie in different sections.
            same_section = (
                [s.getName() for s in sections_at(prev.getStart())]
                == [s.getName() for s in sections_at(rng.getStart())]
            )
            if same_section and not record_changes.has_redline_covering(model, prev):
                doomed = text_obj.createTextCursorByRange(prev.getStart())
                doomed.gotoRange(rng.getEnd(), True)
                # ODT save hides deletions (SwXMLWriter::Write_, sw/source/filter/xml/wrtxml.cxx),
                # and restoring them moves the range with SwMoveFlags::ALLFLYS
                # (SwRangeRedline::MoveFromSection, sw/source/core/doc/docredln.cxx), which moves
                # any AT_PARAGRAPH object off the predecessor when the deletion starts at its end.
                # When the struck text keeps a comment, the import paragraph opens at the
                # predecessor's end before the struck break, so the predecessor keeps its objects.
                if has_comments or (
                    not prefer_following
                    and not anchors_paragraph_objects(paragraph_at(text_obj, prev))
                ):
                    return "previous", doomed, False
                # The fallbacks below open the new paragraph at this paragraph's start, where
                # LibreOffice joins it to the recording author's own pending insertion that ends
                # the predecessor (follows_own_insertion); opening at the predecessor's end, as
                # for a kept comment, keeps the break and the predecessor's objects.
                if record_changes.follows_own_insertion(model, rng):
                    return "previous", doomed, True
    if not has_comments:
        following = text_obj.createTextCursorByRange(rng.getEnd())
        if following.goRight(1, True) and following.getString() in html_import.PARAGRAPH_BREAKS:
            following_para = text_obj.createTextCursorByRange(following.getEnd())
            # SwRangeRedline::HasValidRange (sw/source/core/doc/docredln.cxx) rejects a deletion whose ends lie in different sections.
            same_section = (
                [s.getName() for s in sections_at(rng.getEnd())]
                == [s.getName() for s in sections_at(following.getEnd())]
            )
            if same_section and not html_import.starts_new_page(following_para) and not record_changes.has_redline_overlapping(model, rng):
                doomed = text_obj.createTextCursorByRange(rng.getStart())
                doomed.gotoRange(following.getEnd(), True)
                return "following", doomed, False
    return "text", rng, False


def clear_or_strike(model: Any, doomed: Any, *, keep_para_objects: bool = False) -> bool:
    """Clear or strike *doomed*, keeping comments when recording and ``AT_PARAGRAPH`` objects when *keep_para_objects* is True."""
    if keep_para_objects and not record_changes.is_recording_changes(model):
        clear_range_keeping_para_objects(doomed.getText(), doomed)
        return False
    return strike_keeping_comments(model, doomed)


def _replace_whole_paragraphs(
    model: Any,
    ctx: Any,
    rng: Any,
    content: str,
    *,
    hosts: Sequence[host_para_props.HostPara | None],
    old_table_names: Sequence[str] = (),
    break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
    keep_para_objects: bool = False,
) -> write_report.WriteReport:
    """Replace whole-paragraph *rng* with block *content*, recorded or not.

    ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx``) places
    every imported block before the target paragraph. While recording, we choose
    one of three deletion shapes:

    1. ``"previous"`` (preferred): strike the preceding paragraph break plus
       the old text (``¶old``) when a live, untracked break precedes *rng* in
       the same section, either the struck text keeps a comment anchor or the
       preceding paragraph anchors no ``AT_PARAGRAPH`` object (frame, picture,
       shape, or embedded object—ODT save hides deletions via
       ``SwXMLWriter::Write_`` and restores them with ``SwMoveFlags::ALLFLYS``
       in ``SwRangeRedline::MoveFromSection``, which would carry those objects
       onto the struck paragraph when the deletion starts at the predecessor's
       end, whereas a kept comment opens the import paragraph there first),
       *content* does not end with a table (a trailing table leaves a leftover
       empty paragraph after it that ``drop_leftover_paragraph`` must merge
       forward into the struck paragraph rather than into a live follower), and
       either the struck text keeps a comment anchor or *rng* carries no range
       bookmark to preserve (without a kept comment, spanning ``"previous"``
       leaves the bookmark start at the preceding paragraph's end on Accept
       All, making ``GetReference`` empty; with a kept comment, the new blocks
       import before the struck break so the bookmark lands on them). Because
       the deletion starts mid-paragraph, the join on Accept keeps the
       predecessor and leaves the follower untouched. Because
       ``DocumentRedlineManager::AppendRedline``
       (``sw/source/core/doc/DocumentRedlineManager.cxx``) copies the
       predecessor's style and direct paragraph attributes onto every struck
       paragraph (and resets whole-node character attributes via
       ``SetTextFormatColl``), and ``CallParser`` captures the import target's
       ``GetParaAttr``, we restore every struck paragraph's own style, direct
       properties, numbering (level and restart included), and whole-paragraph
       character properties untracked, then split at the end of the struck text
       into a fresh paragraph for the import—leaving the struck text first and
       the new blocks after while pending. When the struck text keeps a comment
       anchor (``strike_keeping_comments`` returned True), holds a legacy form
       field (any ``TextFieldStart``/``Separator``/``End``/``StartEnd`` portion,
       because LibreOffice's Accept and Reject throw after an ODF export when
       the insertion starts at the end of a struck form-field paragraph), or the
       predecessor ends in the recording author's own pending insertion
       (``follows_own_insertion``), the fresh paragraph opens at the predecessor's
       end instead, so the new blocks come first while pending and Accept All
       leaves any kept comments at the end of the last new paragraph; under
       ``keep_layout`` that paragraph gets the first struck paragraph's saved
       format back because the split copied the predecessor's.
    2. ``"following"`` (first-paragraph / anchored-predecessor / trailing-table /
       range-bookmark fallback): strike ``old¶`` when the struck text keeps no
       comment anchor (``_deletion_shape`` explains why) and ``"previous"`` is
       unavailable, the preceding paragraph anchors an ``AT_PARAGRAPH`` object,
       *content* ends with a table, or *rng* carries a range bookmark to
       preserve, the follower is in the same section and does not start a new
       page, and no pending redline overlaps *rng*, then open the fresh
       paragraph before the struck text. ``"following"`` is not used for an
       anchored predecessor or a range bookmark when the predecessor ends in the
       recording author's own pending insertion; that write opens the import at
       the predecessor's end.
    3. ``"text"``: strike only *rng* when neither break is safe, or when the
       struck text keeps a comment anchor and ``"previous"`` is unavailable or
       *content* ends with a table; one empty paragraph remains after Accept
       (for a text's first paragraph before a table, section edge, or document
       end, or for a kept comment under those conditions), holding any kept
       comments and keeping its numbering.

    After splitting, ``restore_numbering`` restores numbering, level, restart,
    and ``NumberingIsNumber`` untracked on the first struck paragraph under
    ``"following"`` and ``"text"`` (and on the import target when
    ``keep_layout`` is True), countering ``SwTextNode::MakeNewTextNode``
    (``sw/source/core/txtnode/ndtxt.cxx``) forcing ``SetCountedInList(true)`` and
    resetting restart flags on the tail. ``keep_layout`` preserves layout and
    uniform font when the first imported block is plain ``<p>``/text, a block
    naming the host's style (unless it starts a same-kind list followed by
    another list), or a same-kind list that is the only list in the content and
    has 1 or as many items as the replaced old list paragraphs (in which case
    later items of that list also take the first item's ``ListId`` and
    ``NumberingStyleName`` unless they ask for another list or would change
    between bullet and number), while other headings, lists, tables, and
    differently styled blocks reset layout. When
    the first paragraph keeps its layout, it gets its saved direct
    paragraph properties back, and each later paragraph gets back the properties
    of the old paragraph at the same position under the rules of
    ``restore_host_para_props``. The leftover synthetic paragraph is dropped
    untracked because that break is our own new insertion.
    """
    text_obj = rng.getText()
    cursor = text_obj.createTextCursorByRange(rng.getStart())
    doomed = rng
    recording = record_changes.is_recording_changes(model)
    host_style = cursor.getPropertyValue("ParaStyleName")
    host_styles = _host_styles(rng)
    list_tag = _direct_list_tag(cursor)
    # A mixed range (or a heading, which _host_styles maps to None) counts as one item
    # so only a single-item same-kind list keeps the first paragraph's layout.
    list_items = len(host_styles) if host_styles and all(h is not None and h.in_list for h in host_styles) else 1
    layout = html_import_styles.first_block_layout(content, host_style, list_tag, list_items)
    keep_layout = layout.keep_layout
    auto_list_rules = html_import_styles.collect_auto_list_rules(
        model, text_obj, content, extracted=layout.extracted
    )
    kept_char = language_at_start(rng)
    if keep_layout:
        kept_char |= _direct_uniform_font(text_obj.createTextCursorByRange(rng))
    shape = "text"
    import_first = False
    end_cur = text_obj.createTextCursorByRange(rng.getEnd())
    fmt: dict[str, Any] = {}
    struck_fmts: tuple[tuple[Any, dict[str, Any]], ...] = ()
    extend_bms: list[RecordedRangeBookmark] = []
    kept_fields: field_restore.RangeFields | None = None
    struck_form_field = False
    if recording:
        fmt = html_import.paragraph_format(cursor, rng)
        extend_bms = recorded_range_bookmarks(model, rng)
        kept_fields = field_restore.range_fields(model, rng)
        # A trailing table leaves a leftover empty paragraph after it that drop_leftover_paragraph
        # merges forward into the next paragraph; that follower must be the struck paragraph, not a live one.
        # A range bookmark to preserve, and a predecessor that anchors an AT_PARAGRAPH object, ask for
        # "following" so the new block precedes the struck one and Accept All keeps a bookmark start on
        # the new paragraph (SwGetRefField reads from the start node). A kept comment is sent to
        # "previous" (importing before the struck break) or "text". When that predecessor ends in the
        # recording author's own pending insertion, the import opens at the predecessor's end instead,
        # so Reject All keeps the break and the predecessor's objects.
        shape, doomed, import_first = _deletion_shape(
            model,
            text_obj,
            rng,
            ends_with_table=content_ends_with_table(content),
            prefer_following=any(b.para_index == 0 for b in extend_bms),
        )
        if shape == "previous":
            struck_fmts = _snapshot_struck_paragraphs(text_obj, rng, first_fmt=fmt)
            # ODF export hides and re-shows redlines (SwXMLWriter::Write_,
            # sw/source/filter/xml/wrtxml.cxx), making Accept/Reject throw std::out_of_range if an
            # insertion starts at the end of a struck form-field paragraph.
            struck_form_field = bool(record_changes.range_portions(rng, FORM_FIELD_PORTIONS))
    else:
        # Before the delete: on the emptied paragraph this reset cannot be undone, and
        # Undo would bring the old text back without its font, size and language.
        reset_direct_char_formatting(text_obj.createTextCursorByRange(rng), kept_char)
    saved_bookmarks = bookmarks_in_range(rng)
    replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bookmarks)
    struck_bm_names = struck_bookmark_names(saved_bookmarks, extend_bms) if recording else frozenset()
    with deletion_author_or_noop(model, doomed, strict=True):
        kept_comments = clear_or_strike(model, doomed, keep_para_objects=keep_para_objects)
    if not recording and replaced_bm_names:
        # Dispose point bookmarks and cross-reference heading bookmarks that survived setString("")
        # on the emptied paragraph so re-importing the same name never mints "... Copy 1".
        dispose_bookmarks(model, replaced_bm_names)
    struck_first: Any = None
    if recording:
        if shape == "previous":
            import_before = kept_comments or struck_form_field or import_first
            struck = text_obj.createTextCursorByRange(cursor.getStart())
            struck.gotoRange(end_cur.getStart(), True)
            # Untracked inside _restore_struck_paragraphs so restoring does not add a Format
            # redline over the Delete redline: the deletion starts at the predecessor's end, so
            # AppendRedline (tdf#119571, DocumentRedlineManager.cxx) restyled every struck
            # paragraph from it, and CallParser reads GetParaAttr from the import target.
            _restore_struck_paragraphs(model, text_obj, struck, struck_fmts)
            # When the struck text keeps a comment anchor, holds a form field, or follows the
            # recording author's own pending insertion, open the import paragraph at the
            # predecessor's end, before the struck break: kept comment anchors then join the last
            # new paragraph on Accept, a form-field paragraph avoids starting a tracked insertion
            # at the struck paragraph's end, and Reject All keeps the break instead of joining it
            # to that insertion. Because the deletion starts mid-paragraph, sw_GetJoinFlags
            # (sw/source/core/doc/docedt.cxx) keeps that paragraph's node and style. Splitting
            # at the predecessor's end copies its attributes (SwTextNode::SplitContentNode,
            # sw/source/core/txtnode/ndtxt.cxx), so keep_layout puts the first struck
            # paragraph's saved format back onto the new one.
            if import_before:
                cursor = text_obj.createTextCursorByRange(doomed.getStart())
                text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
                struck_first = text_obj.createTextCursorByRange(cursor.getStart())
                struck_first.gotoNextParagraph(False)
            else:
                text_obj.insertControlCharacter(end_cur, PARAGRAPH_BREAK, False)
                cursor = end_cur
            with record_changes.record_changes(model, False):
                if not keep_layout:
                    html_import.drop_absorb_paragraph_props(cursor)
                elif import_before:
                    html_import.restore_paragraph_format(model, cursor, fmt)
                else:
                    html_import.restore_numbering(cursor, fmt)
                reset_direct_char_formatting(cursor, kept_char)
        else:
            text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.goLeft(1, False)
            struck_first = text_obj.createTextCursorByRange(cursor.getStart())
            struck_first.gotoNextParagraph(False)
            # Untracked: the fresh paragraph copies the struck paragraph's formatting, and a
            # recorded reset would add a Format redline. The struck paragraph keeps its own for Reject.
            with record_changes.record_changes(model, False):
                html_import.restore_numbering(struck_first, fmt)
                if not keep_layout:
                    html_import.drop_absorb_paragraph_props(cursor)
                else:
                    html_import.restore_numbering(cursor, fmt)
                reset_direct_char_formatting(cursor, kept_char)
    elif not keep_layout:
        if html_import.drop_absorb_paragraph_props(cursor) and kept_char:
            # SetTextFormatColl resets whole-node direct Char* on the emptied paragraph; put kept_char back.
            for name, value in kept_char.items():
                if cursor.getPropertyValue(name) != value:
                    cursor.setPropertyValue(name, value)
    anchor = insert_start_anchor(text_obj, cursor)
    skip = elements_before_import(text_obj, anchor, cursor)
    if recording and shape == "previous":
        para = next(iter_elements(cursor.createEnumeration()), None)
        if para is not None and para.getPropertyValue("ParaStyleName") != host_style:
            # Splitting into a different follow style (e.g. Heading 1 -> Text body) leaves the
            # old style's CharHeight as direct formatting; SwXParagraph::setPropertyToDefault
            # (unoparagraph.cxx) clears it via SwDoc::ResetAttrs (docfmt.cxx).
            with record_changes.record_changes(model, False):
                para.setPropertyToDefault("CharHeight")
    report = html_import.import_and_drop_leftover(
        model,
        ctx,
        cursor,
        content,
        replaced_bookmarks=replaced_bm_names,
        struck_bookmarks=struck_bm_names,
        auto_list_rules=auto_list_rules,
        old_table_names=old_table_names,
        host_styles=host_styles,
    )
    first_host = hosts[0] if hosts else None
    whole_hosts = hosts if keep_layout else (None, *hosts[1:])
    whole_stamped = host_para_props.imported_para_props(first_host) if keep_layout else {}
    new_elems: list[Any] | None = None
    if host_para_props.hosts_have_props(whole_hosts) or whole_stamped:
        new_elems = elements_in_span(text_obj, anchor, cursor, skip=skip)
        host_para_props.restore_host_para_props(
            model,
            new_elems,
            whole_hosts,
            content,
            stamped=whole_stamped,
            first_host_kept=True,
        )
    if layout.rejoin_list:
        if new_elems is None:
            new_elems = elements_in_span(text_obj, anchor, cursor, skip=skip)
        _rejoin_first_list(model, new_elems, layout.extracted.records, auto_list_rules.values())
    if kept_fields is not None and report.added_content:
        field_restore.restore_flattened_fields(
            model,
            text_obj,
            kept_fields,
            elements_in_span(text_obj, anchor, cursor, skip=skip) if new_elems is None else new_elems,
        )
    if not recording:
        host_para_props.raise_if_direct_breaks_lost(
            hosts,
            (lambda: elements_in_span(text_obj, anchor, cursor, skip=skip)) if new_elems is None else new_elems,
            code=break_error_code,
        )
    if recording and extend_bms and report.added_content:
        extend_recorded_bookmarks(
            model,
            text_obj,
            extend_bms,
            anchor,
            cursor,
            markers=report.bookmark_markers,
            block=True,
            before_struck=struck_first,
        )
    elif not recording and saved_bookmarks:
        restore_omitted_replaced_bookmarks(model, text_obj, anchor, cursor, saved_bookmarks)
    return report


def lo_style_for_replaced_range(
    content: str,
    text_range: Any,
    *,
    edges: tuple[bool, bool] | None = None,
) -> tuple[bool, write_report.StyleSkipCode | None]:
    """Determine whether to apply block data-lo-style, data-lo-list*, or data-lo-para on a replaced range.

    Whole-paragraph selections apply all block attributes. Partial selections mask the partial
    first/last block so pre-existing neighbor text is not restyled, apply attributes on any
    strictly-inner whole blocks, and return ``"STYLE_IGNORED_PARTIAL_MATCH"`` when a masked edge
    block carried an attribute.
    """
    extracted = html_import_styles.extract_block_lo_styles(content)
    if not extracted.has_block_attrs():
        return False, None
    at_start, at_end = edges if edges is not None else range_paragraph_edges(text_range)
    if at_start and at_end:
        return True, None
    if html_import.within_one_paragraph(text_range):
        has_lo = any(extracted.block_has_attrs(i) for i in range(len(extracted.records)))
        return False, "STYLE_IGNORED_PARTIAL_MATCH" if has_lo else None
    masked = extracted.edge_indices(skip_first=not at_start, skip_last=not at_end)
    has_unmasked = extracted.masked(masked).has_block_attrs()
    has_masked = any(extracted.block_has_attrs(i) for i in masked)
    return has_unmasked, "STYLE_IGNORED_PARTIAL_MATCH" if has_masked else None


def insert_into_empty_paragraph(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    apply_styles: bool,
    recording: bool,
    old_table_names: Sequence[str] = (),
) -> write_report.WriteReport:
    """Import *content* into an empty paragraph, opening a fresh paragraph when recording."""
    # Recording: the import would reuse the empty paragraph's node, and Reject's join keeps that
    # node with the imported style (sw_GetJoinFlags, docedt.cxx), so the content goes
    # into a fresh paragraph after it. After a trailing table the leftover stays: merged
    # into a non-empty follower, Reject would join the empty paragraph into that follower
    # and lose it.
    if recording:
        cursor.getText().insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    # Not recording: the content takes the empty line; the leftover would otherwise
    # stay behind in the follow style of the paragraph
    # (SwTextNode::MakeNewTextNode, ndtxt.cxx).
    return html_import.import_and_drop_leftover(
        model,
        ctx,
        cursor,
        content,
        apply_styles=apply_styles,
        merge_forward_after_table=not recording,
        old_table_names=old_table_names,
    )


class BlockReplacePlan(NamedTuple):
    """Pre-clear style and tail-preservation plan for replacing a text range with block HTML."""

    apply_styles: bool
    whole_paragraphs: bool
    note: write_report.StyleSkipCode | None
    skip_first_style: bool = False
    skip_last_style: bool = False
    end_fmt: dict[str, Any] | None = None
    auto_list_rules: dict[str, str] | None = None
    hosts: tuple[host_para_props.HostPara | None, ...] = ()
    recorded_bookmarks: tuple[RecordedRangeBookmark, ...] = ()
    struck_bookmarks: frozenset[str] = frozenset()
    struck_fmts: tuple[tuple[Any, dict[str, Any]], ...] = ()
    kept_fields: field_restore.RangeFields | None = None


def block_range_replace_flags(
    model: Any, rng: Any, content: str
) -> BlockReplacePlan:
    """Compute replacement flags and pre-clear tail formatting, and snapshot every covered paragraph.

    Read these before *rng* is cleared. When ``whole_paragraphs`` is False the caller empties
    *rng* itself, through the range and deletion author it uses for its own deletions.
    """
    at_start, at_end = range_paragraph_edges(rng)
    apply_styles, note = lo_style_for_replaced_range(content, rng, edges=(at_start, at_end))
    whole_paragraphs = at_start and at_end
    hosts = host_para_props.range_host_paragraphs(rng)
    if whole_paragraphs:
        return BlockReplacePlan(apply_styles, True, note, hosts=hosts)
    skip_first, skip_last = not at_start, not at_end
    recording = record_changes.is_recording_changes(model)
    text_obj = rng.getText()
    # Capture the end paragraph's full pre-clear format for both untracked and recorded tail
    # rejoins: untracked delete joins across it, and recorded HTML import splits it through
    # SwTextNode::MakeNewTextNode (ndtxt.cxx:3135-3163), which strips RES_KEEP, RES_PARATR_SPLIT,
    # RES_BREAK, and RES_PAGEDESC from the tail node. A mid-paragraph selection imports before
    # the struck text, so the node after that import cursor is not the end paragraph; a recorded
    # write that starts at a paragraph start imports at the end paragraph's start.
    # paragraph_format captures BreakType/PageDescName/PageNumberOffset via HOST_PARA_PROPERTIES
    # so the rejoined tail keeps its break/page style; untracked writes verify restoration via
    # raise_if_direct_breaks_lost inside the undo group and roll back if any break is lost.
    end_fmt = (
        html_import.paragraph_format(text_obj.createTextCursorByRange(rng.getEnd()))
        if skip_last
        else None
    )
    auto_list_rules = (
        html_import_styles.collect_auto_list_rules(model, text_obj, content)
        if apply_styles
        else None
    )
    if recording:
        rec_bms = tuple(recorded_range_bookmarks(model, rng))
        struck_bms = struck_bookmark_names(bookmarks_in_range(rng), rec_bms)
        kept_fields = field_restore.range_fields(model, rng)
        # When a recorded deletion starts mid-paragraph and spans paragraphs, AppendRedline
        # (tdf#119571, DocumentRedlineManager.cxx) runs lcl_CopyStyle from the first paragraph
        # onto every subsequent non-table paragraph in rng; snapshot them so
        # import_block_range_replace can restore them untracked after the caller's clear.
        struck_fmts = (
            _snapshot_struck_paragraphs(text_obj, rng, skip_first=True)
            if skip_first
            else ()
        )
    else:
        rec_bms = ()
        struck_bms = frozenset()
        struck_fmts = ()
        kept_fields = None
    return BlockReplacePlan(
        apply_styles,
        False,
        note,
        skip_first,
        skip_last,
        end_fmt,
        auto_list_rules,
        hosts,
        rec_bms,
        struck_bms,
        struck_fmts,
        kept_fields,
    )


def _rejoin_recorded_tail(
    model: Any,
    text_obj: Any,
    tail: Any,
    *,
    end_fmt: dict[str, Any] | None,
    first_anchor: Any,
    distinct_start_host: bool,
) -> None:
    """Join the host paragraph's tail onto the last imported block of a recorded partial block write.

    ``SwHTMLParser::CallParser`` (sw/source/filter/html/swhtml.cxx:571-574) splits the host node
    and ``SwHTMLParser::Continue`` (:821-906) leaves the tail in its own paragraph after block HTML,
    so *tail* (the import cursor, which the import leaves right after the imported content) starts a
    new paragraph and Accept All would keep the tail split off. That break lies inside the
    agent's own pending insertion, and a deletion by the insertion's author inside it removes the text
    instead of recording a Delete (``DocumentRedlineManager::PreAppendDeleteRedline``, Insert case,
    sw/source/core/doc/DocumentRedlineManager.cxx). The join keeps the last imported paragraph and drops
    the joined-away paragraph's attributes (``sw_GetJoinFlags``, sw/source/core/doc/docedt.cxx). When
    *end_fmt* is set (the replaced range ended inside a paragraph; captured before the clear and
    split), it is restored onto the merged paragraph untracked so Accept All keeps the end
    paragraph's style and direct properties. When *distinct_start_host* is true and the merged
    paragraph is still the first imported paragraph (single-block mid-paragraph replace), the
    joined-away paragraph's own format is restored instead. When the replaced range ended at the
    paragraph end (*end_fmt* is None), the last imported block keeps its own format, matching the
    untracked path.
    """
    after = text_obj.createTextCursorByRange(tail.getStart())
    if not after.isStartOfParagraph():
        return
    after_fmt = html_import.paragraph_format(after) if end_fmt is not None and distinct_start_host else None
    if not html_import.delete_preceding_break(after):
        return
    if end_fmt is None:
        return
    fmt: dict[str, Any] | None = end_fmt
    if distinct_start_host:
        first_para = text_obj.createTextCursorByRange(
            insert_start_from_anchor(text_obj, first_anchor, after).getStart()
        )
        first_para.gotoStartOfParagraph(False)
        after_para = text_obj.createTextCursorByRange(after.getStart())
        after_para.gotoStartOfParagraph(False)
        if text_obj.compareRegionStarts(first_para, after_para) == 0:
            fmt = after_fmt
    if fmt is None:
        return
    with record_changes.record_changes(model, False):
        html_import.restore_paragraph_format(model, after, fmt)


def import_block_range_replace(
    model: Any,
    ctx: Any,
    rng: Any,
    cursor: Any,
    content: str,
    plan: BlockReplacePlan,
    *,
    old_table_names: Sequence[str] = (),
    break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
    keep_para_objects: bool = False,
) -> write_report.WriteReport:
    """Import block/mixed *content* into *rng* after ``block_range_replace_flags`` and the caller's clear."""
    if plan.whole_paragraphs:
        report = _replace_whole_paragraphs(
            model,
            ctx,
            rng,
            content,
            hosts=plan.hosts,
            old_table_names=old_table_names,
            break_error_code=break_error_code,
            keep_para_objects=keep_para_objects,
        )
    else:
        text_obj = cursor.getText()
        recording = record_changes.is_recording_changes(model)
        # A recorded partial block write that starts at a paragraph start imports at the
        # start of the range's last paragraph, inside the struck text, so each surviving
        # paragraph has one role. The first old paragraph is never written, so Reject keeps
        # it; the first imported paragraph survives Accept (sw_GetJoinFlags,
        # sw/source/core/doc/docedt.cxx); the rejoined tail is the only node Reject keeps
        # from the end paragraph, so it takes end_fmt. LibreOffice splits the Delete
        # redline around the insertion.
        if recording and not plan.skip_first_style and len(plan.hosts) > 1:
            cursor = text_obj.createTextCursorByRange(rng.getEnd())
            cursor.gotoStartOfParagraph(False)
        after_struck = recording and text_obj.compareRegionStarts(cursor.getStart(), rng.getStart()) != 0
        if plan.struck_fmts:
            # Untracked inside _restore_struck_paragraphs so restoring does not add a Format
            # redline over the Delete redline: the deletion started mid-paragraph and spanned
            # paragraphs, so AppendRedline (tdf#119571, DocumentRedlineManager.cxx) restyled
            # every subsequent non-table paragraph in rng from the first paragraph.
            _restore_struck_paragraphs(model, text_obj, rng, plan.struck_fmts, skip_first=True)
        first_anchor = insert_start_anchor(text_obj, cursor)
        skip = elements_before_import(text_obj, first_anchor, cursor)
        target = host_para_props.range_host_paragraphs(cursor)[0]
        tail_pos: Any = None
        with html_import.IsolateInlineImportCursor(model, text_obj, cursor) as iso:
            report = html_import.insert_mixed_or_plain_html(
                model,
                ctx,
                cursor,
                content,
                apply_styles=plan.apply_styles,
                struck_bookmarks=plan.struck_bookmarks,
                auto_list_rules=plan.auto_list_rules,
                exit_list=html_import.cursor_in_list(cursor),
                skip_first_style=plan.skip_first_style,
                skip_last_style=plan.skip_last_style,
                old_table_names=old_table_names,
            )
            # SwHTMLParser::CallParser (sw/source/filter/html/swhtml.cxx:571-574) splits the host
            # node and SwHTMLParser::Continue (:821-906) leaves the surviving tail in its own
            # paragraph after block HTML. Untracked, right_mark marks the tail and deleting that
            # break rejoins it, restoring the tail's pre-clear format below. While recording,
            # IsolateInlineImportCursor does nothing, and _rejoin_recorded_tail joins at the import
            # cursor and restores the end paragraph's pre-clear format onto the tail.
            if iso.right_mark is not None and report.added_content:
                if uno_read(lambda: iso.right_mark.isStartOfParagraph(), False):
                    html_import.delete_preceding_break(text_obj.createTextCursorByRange(iso.right_mark.getStart()))
                if plan.end_fmt is not None:
                    tail_pos = text_obj.createTextCursorByRange(iso.right_mark.getEnd())
            elif report.added_content and recording:
                _rejoin_recorded_tail(
                    model,
                    text_obj,
                    cursor,
                    end_fmt=plan.end_fmt,
                    first_anchor=first_anchor,
                    distinct_start_host=not after_struck and len(plan.hosts) > 1,
                )
        # Rejoining the tail leaves the merged last paragraph with the imported block's format, so
        # restore the tail's original style, direct properties, and numbering (ListId, level, restart)
        # like a paste. Skip when the tail stayed in the first imported paragraph (single-paragraph
        # replace keeps the leading host paragraph). While recording, tail_pos is None and
        # _rejoin_recorded_tail handles the restore above.
        if plan.end_fmt is not None and tail_pos is not None:
            first_para = text_obj.createTextCursorByRange(
                insert_start_from_anchor(text_obj, first_anchor, cursor).getStart()
            )
            first_para.gotoStartOfParagraph(False)
            tail_para = text_obj.createTextCursorByRange(tail_pos.getStart())
            tail_para.gotoStartOfParagraph(False)
            if text_obj.compareRegionStarts(first_para, tail_para) != 0:
                html_import.restore_paragraph_format(model, tail_para, plan.end_fmt)
        # A partial first edge keeps the host's head; a partial last edge is the rejoined tail,
        # restored above and left out of this restore. A write starting at a paragraph start
        # imports into the end paragraph whether recorded or not (sw_GetJoinFlags,
        # sw/source/core/doc/docedt.cxx, when untracked; the struck end paragraph when
        # recording), so stamped is that paragraph's ABSORB_PARA_PROPERTIES attributes (from
        # SetTextCollAttrs stamping and MakeNewTextNode copying, ndtxt.cxx:3117-3163, :3243),
        # slot 0 takes hosts[0], and later elements are unmapped on count mismatch.
        if len(plan.hosts) > 1:
            tail = 1 if plan.skip_last_style else 0
            partial_hosts = (
                None if plan.skip_first_style else plan.hosts[0],
                *plan.hosts[1 : len(plan.hosts) - tail],
            )
            partial_stamped = host_para_props.imported_para_props(target)
            new_elems: list[Any] | None = None
            if host_para_props.hosts_have_props(partial_hosts) or partial_stamped:
                new_elems = elements_in_span(text_obj, first_anchor, cursor, skip=skip)
                host_para_props.restore_host_para_props(
                    model,
                    new_elems[: len(new_elems) - tail],
                    partial_hosts,
                    content,
                    stamped=partial_stamped,
                    first_host_kept=True,
                )
            if not recording:
                host_para_props.raise_if_direct_breaks_lost(
                    plan.hosts,
                    (lambda: elements_in_span(text_obj, first_anchor, cursor, skip=skip)) if new_elems is None else new_elems,
                    partial_last=plan.skip_last_style,
                    code=break_error_code,
                )
        # Snapshot was taken in block_range_replace_flags before the caller cleared rng.
        # _rejoin_recorded_tail has already deleted the import's trailing break, so
        # imported_span holds only the imported text with boundary paragraphs clipped.
        if plan.kept_fields is not None and report.added_content:
            field_restore.restore_flattened_fields(
                model,
                text_obj,
                plan.kept_fields,
                list(iter_elements(imported_span(text_obj, first_anchor, cursor).createEnumeration())),
            )
        if plan.recorded_bookmarks and report.added_content:
            extend_recorded_bookmarks(
                model,
                text_obj,
                plan.recorded_bookmarks,
                first_anchor,
                cursor,
                markers=report.bookmark_markers,
                block=len(plan.hosts) > 1,
                partial_first=plan.skip_first_style,
            )
    if plan.note:
        report.style_skips.append(plan.note)
    return report
