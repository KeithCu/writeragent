# Copyright (c) 2025-2026 Keith C. Ivey
# Distributed under the terms of the GNU General Public License v3 or later.
"""Range and flow copy helpers for LibreOffice Writer documents.

Clones paragraphs, tables, fields, and direct formatting into scratch documents
without clipboard transferables or XHTML filter roundtrips.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Iterator, Literal, NamedTuple, Sequence, cast

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.framework.errors import best_effort, reraise_if_disposed, uno_read
from plugin.framework.uno_context import lo_version_below, supports_service, uno_any, uno_same
from plugin.doc.text_helpers import (
    FAILED,
    DeletionState,
    TrackedDeletions,
    anchored_shapes,
    get_string_without_tracked_deletions,
    go_right,
    iter_elements,
    iter_portions,
    textfield_service_name,
    visible_portions,
)
from plugin.writer.math.math_mml_export import (
    OBJECT_REPLACEMENT,
    has_visible_non_math_text,
    is_display_formula_paragraph,
    portion_math_embed,
    read_starmath,
)
from .xhtml_style_postprocess import DELETED_MARK, encode_xhtml_id

log = logging.getLogger("writeragent.writer")



def record_math_placeholder(records: list[tuple[str, str, bool]], emb: Any, *, display_block: bool) -> str:
    ph = chr(0xE000 + len(records))
    records.append((ph, read_starmath(emb), display_block))
    return ph


def demote_display(records: list[tuple[str, str, bool]], start: int) -> None:
    """Mark recorded formulas from *start* onward as inline (same rule as ``iter_writer_math_objects``)."""
    records[start:] = [(ph, sm, False) for ph, sm, _d in records[start:]]


def portion_field(portion: Any) -> Any:
    return uno_read(lambda: portion.getPropertyValue("TextField"), None)


def copy_text_run(portion: Any, dest_text: Any, cursor: Any, chunk: str) -> None:
    start = cursor.getStart()
    dest_text.insertString(cursor, chunk, False)
    run = dest_text.createTextCursorByRange(start)
    run.gotoRange(cursor.getEnd(), True)
    # One call per range instead of one per property: a table read copies a run per cell.
    wanted = portion.getPropertyValues(_COPIED_CHAR_PROPERTIES)
    # CharStyleName and HyperLinkURL are the first two names. A link inherits
    # blue and underline, so later values are compared with what the link gives the run.
    for name, value in zip(_COPIED_CHAR_PROPERTIES[:2], wanted[:2]):
        if value:
            best_effort(lambda: run.setPropertyValue(name, value), "copy_text_run: refused property")
    current = run.getPropertyValues(_COPIED_CHAR_PROPERTIES)
    for name, value, have in zip(_COPIED_CHAR_PROPERTIES, wanted, current):
        if value != have:
            best_effort(lambda: run.setPropertyValue(name, value), "copy_text_run: refused property")
    cursor.gotoRange(run.getEnd(), False)


def _paint_field(portion: Any, dest_text: Any, cursor: Any) -> None:
    """Copy *portion*'s character properties onto the field just inserted at *cursor*.

    A field has no text run for ``copy_text_run`` to paint, so without this a
    7pt page number comes back at the default size. The cursor sits after the
    field; a field is one cursor step.
    """
    run = dest_text.createTextCursorByRange(cursor.getEnd())
    run.goLeft(1, True)
    _copy_properties(portion, run, _COPIED_CHAR_PROPERTIES, run)


def _copy_para_properties_to_end(dest_text: Any, cursor: Any, el: Any) -> None:
    para_cursor = dest_text.createTextCursor()
    para_cursor.gotoEnd(False)
    para_cursor.gotoStartOfParagraph(False)
    para_cursor.gotoEndOfParagraph(True)
    _copy_properties(el, para_cursor, _COPIED_PARA_PROPERTIES)
    cursor.gotoRange(para_cursor.getEnd(), False)


def _copy_math_or_text(
    portion: Any,
    dest_text: Any,
    dest_cursor: Any,
    math_records: list[Any] | None,
    *,
    display_block: bool = False,
) -> str:
    if math_records is not None:
        emb = portion_math_embed(portion)
        if emb is not None:
            ph = record_math_placeholder(
                math_records,
                emb,
                display_block=display_block,
            )
            dest_text.insertString(dest_cursor, ph, False)
            return ph
    chunk = uno_read(lambda: portion.getString(), "")
    if chunk:
        dest_text.insertString(dest_cursor, chunk, False)
    return chunk


# Direct formatting the range copy carries into the temp document. Whitelists rather than "every
# property": a blanket copy drags UNO structs and page/section properties along, which either fail
# to set or change the temp document's layout. Char* is painted per text portion so a bold run
# inside a sentence survives; Para* is set once per paragraph.
# HyperLink* is not a Char* style. The temp copy is setString, which drops the
# source portion's URL, so the XHTML filter would export the TOC line with no
# href. Full-document export does not use this list; it filters the real model.
# CharStyleName and HyperLinkURL must come first: a run in "Internet link", or a
# run that only has HyperLinkURL, inherits the link's blue and underline, so the
# values after them are compared with what the link gives the run.
# RubyText / RubyPosition / RubyAdjust / RubyCharStyleName are omitted on purpose: they live on the
# empty Ruby *start* mark, not the visible Text run (plugin.doc.text_helpers.visible_portions skips
# empty marks). Painting them from the Text run copies None. Recreating live
# ruby on the temp doc would still glue in XHTML (no text:ruby rule). Range
# export instead rewrites HTML from source spans (inject_ruby_into_html).
_COPIED_CHAR_PROPERTIES = (
    "CharStyleName", "HyperLinkURL", "CharFontName", "CharHeight", "CharWeight", "CharPosture",
    "CharUnderline", "CharStrikeout", "CharColor", "CharBackColor", "CharHighlight",
    "CharCaseMap", "CharEscapement", "CharEscapementHeight", "CharHidden", "CharKerning",
    "HyperLinkName", "HyperLinkTarget",
)
# Every UNO property that html_import_styles._para_writers() sets must be listed
# in _COPIED_PARA_PROPERTIES or _PARA_LEVEL_CHAR_PROPERTIES so range, selection,
# and header reads (as well as page-style clone) carry it into the destination.
# test_every_para_writer_property_is_copied_by_range_reads pins this coverage.
# ParaLineSpacing holds a LineSpacing struct; pyuno compares structs by value, so
# an inherited line spacing equal to the style's value is still skipped by
# _copy_properties. OutlineLevel carries direct paragraph outline levels so range
# and selection reads emit the same heading tag as full reads.
_COPIED_PARA_PROPERTIES = (
    "ParaLeftMargin", "ParaRightMargin", "ParaTopMargin", "ParaBottomMargin",
    "ParaFirstLineIndent", "ParaAdjust", "ParaBackColor",
    "ParaLineSpacing", "OutlineLevel",
)
# UNO names behind the paragraph-level character properties that
# xhtml_style_postprocess._FODT_TEXT_OVERRIDE_ATTRS reports in data-lo-para. Range and
# selection reads paint them on the scratch paragraph before any run exists so
# the export reports them on the paragraph like the full read does:
# sw/source/core/txtnode/thints.cxx SwTextNode::SetAttr stores character
# attributes on the paragraph when the range covers the whole paragraph text and
# there are no CharFormat hints. Other Char* stay per run because the full read
# does not report them on the paragraph.
_PARA_LEVEL_CHAR_PROPERTIES: tuple[str, ...] = (
    "CharFontName", "CharHeight", "CharWeight", "CharPosture", "CharColor",
    "CharBackColor", "CharHighlight", "CharUnderline", "CharKerning",
)
_RUN_ONLY_CHAR_PROPERTIES: tuple[str, ...] = tuple(
    n for n in _COPIED_CHAR_PROPERTIES if n not in _PARA_LEVEL_CHAR_PROPERTIES
)


def _copy_properties(src: Any, dst: Any, names: tuple[str, ...], style: Any = None) -> None:
    """Copy *names* from one range to another, but only where they differ from *style*.

    *style* is what the copy already inherits: the paragraph style, or the source paragraph for
    paragraph-level character properties. Copying a value equal to what is inherited turns an
    inherited value into a hand-set one on the copy, and the read would then report it as a
    direct override — margin-right:0cm and text-align:left on every paragraph, drowning the one
    indent that was actually set. Detection is by VALUE for the same reason as
    apply_paragraph_style_preserving_direct_char: getPropertyState is not dependable at the
    text-portion level.

    Per-property rather than all-or-nothing: the temp document is a plain Writer doc and does not
    necessarily offer every property the source paragraph carries.
    """
    for name in names:
        try:
            value = src.getPropertyValue(name)
        except Exception:  # noqa: S112 - expected missing property in the per-portion _copy_properties loop
            continue
        if style is not None:
            try:
                if value == style.getPropertyValue(name):
                    continue
            except Exception:  # noqa: S110 - style property missing is expected; compare failure still copies the value
                pass
        try:
            dst.setPropertyValue(name, value)
        except Exception:  # noqa: S112 - dest may lack this property; one miss must not skip the rest or flood the portion loop
            continue


def source_style(model: Any, style_name: str, cache: dict[str, Any]) -> Any:
    """The source document's paragraph-style object for *style_name*, or None. Cached per read."""
    if style_name in cache:
        return cache[style_name]
    style = None
    if style_name:
        style = uno_read(lambda: model.getStyleFamilies().getByName("ParagraphStyles").getByName(style_name), None)
    cache[style_name] = style
    return style


# Holds references to paragraph style proxies cloned into scratch documents.
# These proxies must stay alive until the scratch document is closed; otherwise,
# dropping the proxy during export triggers a race in LibreOffice's style lookup
# (see text_helpers.keep_style_alive). The global deque is bounded (maxlen=256), so placing
# scratch clones there would evict live-document styles.
_scratch_style_holds: dict[int, list[Any]] = {}
# Scratch-document caches keyed by id(temp_doc), released together with style holds.
_synced_scratch_styles: dict[int, set[tuple[str, str]]] = {}
_synced_scratch_doc_props: set[int] = set()


def _hold_scratch_style(temp_doc: Any, clone: Any) -> None:
    _scratch_style_holds.setdefault(id(temp_doc), []).append(clone)


def release_scratch_style_holds(temp_doc: Any) -> None:
    """Release any style proxies and per-doc sync caches held for *temp_doc* after it is closed."""
    doc_id = id(temp_doc)
    _scratch_style_holds.pop(doc_id, None)
    _synced_scratch_styles.pop(doc_id, None)
    _synced_scratch_doc_props.discard(doc_id)


def is_list_rule(name: Any) -> bool:
    """True when *name* is a Writer list numbering rule (non-empty and not ``"Outline"``).

    Matches ``xmloff/source/text/XMLTextNumRuleInfo.cxx`` (``XMLTextNumRuleInfo::Set``)
    and ``sw/source/core/doc/number.cxx:83`` (``SwNumRule::GetOutlineRuleName``).
    """
    return isinstance(name, str) and bool(name) and name != "Outline"


def copy_numbering_rules(src_rules: Any, dest_rules: Any) -> None:
    """Copy level definitions from *src_rules* into *dest_rules* via ``replaceByIndex``.

    Assigning a ``NumberingRules`` wrapper directly across documents copies the source's
    internal ``SwNumRule`` including raw ``SwCharFormat*`` pointers (``unostyle.cxx:1733``);
    copying each level's ``PropertyValue`` sequence lets the destination resolve or allocate
    its own formats safely.
    """
    try:
        count = min(int(src_rules.getCount()), int(dest_rules.getCount()))
    except Exception as exc:
        reraise_if_disposed(exc)
        return
    for lvl in range(count):
        def _copy_level(index: int = lvl) -> None:
            props = tuple(src_rules.getByIndex(index))
            uno.invoke(
                dest_rules,
                "replaceByIndex",
                cast("Any", (index, uno_any("[]com.sun.star.beans.PropertyValue", props))),
            )

        best_effort(_copy_level, f"copy_numbering_rules: level {lvl} failed")


def sync_numbering_style(src_doc: Any, dest_doc: Any, name: str) -> None:
    """Create or update the scratch copy of numbering style *name* from *src_doc*, once per scratch document."""
    synced = _synced_scratch_styles.setdefault(id(dest_doc), set())
    key = ("NumberingStyles", name)
    if key in synced:
        return
    synced.add(key)
    try:
        src_num_fam = src_doc.getStyleFamilies().getByName("NumberingStyles")
        if not src_num_fam.hasByName(name):
            return
        dest_num_fam = dest_doc.getStyleFamilies().getByName("NumberingStyles")
        if not dest_num_fam.hasByName(name):
            clone = dest_doc.createInstance("com.sun.star.style.NumberingStyle")
            dest_num_fam.insertByName(name, clone)
            _hold_scratch_style(dest_doc, clone)
        dest_style = dest_num_fam.getByName(name)
        src_rules = src_num_fam.getByName(name).getPropertyValue("NumberingRules")
        dest_rules = dest_style.getPropertyValue("NumberingRules")
        copy_numbering_rules(src_rules, dest_rules)
        dest_style.setPropertyValue("NumberingRules", dest_rules)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("range export: failed to sync numbering style %r", name, exc_info=True)


def _sync_style_list(src_doc: Any, dest_doc: Any, source: Any) -> None:
    """Create or update the scratch copy of the list style that paragraph style *source* uses."""
    para_num = uno_read(lambda: source.getPropertyValue("NumberingStyleName"), "")
    if is_list_rule(para_num):
        sync_numbering_style(src_doc, dest_doc, para_num)


def _clone_missing_paragraph_style(
    src_doc: Any,
    dest_doc: Any,
    dest_family: Any,
    name: str,
    _chain: tuple[str, ...] = (),
) -> bool:
    """Clone paragraph style *name* and missing ancestors from *src_doc* into *dest_doc*.

    Returns True when *name* already exists in *dest_family* or was successfully cloned and
    inserted. Returns False when the style or an ancestor could not be created, leaving the
    destination style family untouched for *name*.
    """
    try:
        # Boundary: LibrePy ships this module without style_copy.py, and then no style is cloned.
        from .style_copy import copy_direct_style_properties
    except ImportError:
        return False

    if not name or name in _chain or len(_chain) >= 16:
        return False

    try:
        if dest_family.hasByName(name):
            return True
    except Exception as exc:
        reraise_if_disposed(exc)
        return False

    if src_doc is None:
        return False

    try:
        src_family = src_doc.getStyleFamilies().getByName("ParagraphStyles")
        if not src_family.hasByName(name):
            return False
        source = src_family.getByName(name)
    except Exception as exc:
        reraise_if_disposed(exc)
        return False

    parent = ""
    try:
        raw_parent = source.getParentStyle()
        if raw_parent != name:
            parent = raw_parent
    except Exception as exc:
        reraise_if_disposed(exc)

    if parent:
        try:
            has_parent = dest_family.hasByName(parent)
        except Exception as exc:
            reraise_if_disposed(exc)
            has_parent = False
        if not has_parent:
            if not _clone_missing_paragraph_style(src_doc, dest_doc, dest_family, parent, _chain + (name,)):
                return False

    try:
        clone = dest_doc.createInstance("com.sun.star.style.ParagraphStyle")
    except Exception as exc:
        reraise_if_disposed(exc)
        return False

    if parent:
        try:
            clone.setParentStyle(parent)
        except Exception as exc:
            reraise_if_disposed(exc)
            return False

    _sync_style_list(src_doc, dest_doc, source)

    try:
        copy_direct_style_properties(source, clone)
    except Exception as exc:
        reraise_if_disposed(exc)
        return False

    try:
        dest_family.insertByName(name, clone)
    except Exception as exc:
        reraise_if_disposed(exc)
        return False

    _hold_scratch_style(dest_doc, clone)

    # Set FollowStyle only when that name is already in the destination family.
    # A missing follow style must not fail the copy because paragraph export only
    # requires the current style and its inherited ancestors.
    follow = ""
    try:
        follow = source.getPropertyValue("FollowStyle")
    except Exception as exc:
        reraise_if_disposed(exc)

    if follow:
        try:
            if dest_family.hasByName(follow):
                clone.setPropertyValue("FollowStyle", follow)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("failed to set FollowStyle %r on scratch paragraph style %r: %s", follow, name, exc)

    return True


_PAINTED_PARA_PROPERTIES: tuple[str, ...] = _COPIED_PARA_PROPERTIES + _PARA_LEVEL_CHAR_PROPERTIES
# NumberingStyleName runs before OutlineLevel: SwXStyle::SetPropertyValue<RES_PARATR_NUMRULE>
# (sw/source/core/unocore/unostyle.cxx:1993-2009) clears a built-in Heading style's outline
# assignment when switching away from "Outline", so syncing OutlineLevel afterwards restores it.
_SYNCED_STYLE_PROPERTIES: tuple[str, ...] = ("NumberingStyleName",) + _PAINTED_PARA_PROPERTIES


def _sync_existing_paragraph_style(
    src_doc: Any,
    dest_doc: Any,
    dest_family: Any,
    name: str,
    _chain: tuple[str, ...] = (),
) -> None:
    """Copy source definitions onto built-in styles that already exist in *dest_doc*.

    A blank scratch document carries factory values for built-in names like
    ``Standard`` and ``Text body``. Setting one half of a composite item (such as
    ``ParaTopMargin`` in ``RES_UL_SPACE``, ``sw/source/core/unocore/unomapproperties.hxx``)
    materialises the other half from the scratch style; syncing the style, its
    ancestors, and its list style (``NumberingStyleName``) once per scratch document
    keeps inherited values and numbering aligned with *src_doc*.
    """
    if src_doc is None or src_doc is dest_doc or not name or name in _chain or len(_chain) >= 16:
        return
    synced = _synced_scratch_styles.setdefault(id(dest_doc), set())
    key = ("ParagraphStyles", name)
    if key in synced:
        return
    synced.add(key)
    try:
        src_family = src_doc.getStyleFamilies().getByName("ParagraphStyles")
        if not src_family.hasByName(name) or not dest_family.hasByName(name):
            return
        source = src_family.getByName(name)
        dest_style = dest_family.getByName(name)
    except Exception as exc:
        reraise_if_disposed(exc)
        return

    parent = ""
    try:
        raw_parent = source.getParentStyle()
        if raw_parent and raw_parent != name:
            parent = raw_parent
    except Exception as exc:
        reraise_if_disposed(exc)
    if parent:
        _sync_existing_paragraph_style(src_doc, dest_doc, dest_family, parent, _chain + (name,))

    _sync_style_list(src_doc, dest_doc, source)

    for prop in _SYNCED_STYLE_PROPERTIES:
        try:
            src_val = source.getPropertyValue(prop)
            dst_val = dest_style.getPropertyValue(prop)
        except Exception as exc:
            reraise_if_disposed(exc)
            continue
        if src_val == dst_val:
            continue
        try:
            is_direct = source.getPropertyState(prop).value == "DIRECT_VALUE"
        except Exception as exc:
            reraise_if_disposed(exc)
            is_direct = True
        try:
            if is_direct:
                dest_style.setPropertyValue(prop, src_val)
            else:
                dest_style.setPropertyToDefault(prop)
                if dest_style.getPropertyValue(prop) != src_val:
                    dest_style.setPropertyValue(prop, src_val)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("range export: could not sync %s on scratch style %r: %s", prop, name, exc)


def apply_temp_para_style(
    temp_doc: Any,
    temp_cursor: Any,
    style: str,
    src_doc: Any = None,
) -> bool:
    """Apply *style* on the scratch paragraph, cloning or syncing it from *src_doc*.

    A paragraph style missing from the scratch document is copied from the source
    when that document can supply it, and existing built-in styles (plus their
    ancestors) are synced once per scratch document so inherited spacing matches
    the source. If the copy cannot be made, the scratch paragraph stays on its
    factory style so that one missing style does not abort the whole read.
    Returns True if the style was applied to the scratch paragraph, False otherwise.
    """
    if not style:
        return False
    try:
        families = temp_doc.getStyleFamilies()
        para_styles = families.getByName("ParagraphStyles")
        if not para_styles.hasByName(style):
            if not _clone_missing_paragraph_style(src_doc, temp_doc, para_styles, style):
                log.debug(
                    "range export: paragraph style %r could not be cloned into the scratch document; keeping the default",
                    style,
                )
                return False
        if src_doc is not None:
            _sync_existing_paragraph_style(src_doc, temp_doc, para_styles, style)
        temp_cursor.setPropertyValue("ParaStyleName", style)
        return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug(
            "range export: skipped paragraph style %r on the scratch document",
            style,
            exc_info=True,
        )
        return False


def paint_direct_formatting(
    para: Any,
    portions: list[tuple[Any, str]],
    temp_text: Any,
    trim_start: int,
    trim_end: int,
    style: Any = None,
    *,
    base_range: Any = None,
) -> None:
    """Re-apply the source paragraph's direct formatting to the copy just written.

    setString copies plain text only; this second pass repaints direct Para* and paragraph-level
    character properties on the paragraph, then paints each run only where it differs from the
    copy of that run (for those paragraph-level Char* names) or from *style* (for all other Char*
    properties). Every run is compared with the copy after CharStyleName and HyperLinkURL are on
    it, so automatic CharColor is written over the link's inherited blue. When *base_range* is
    given (merging a continuation paragraph across a deleted paragraph break), paragraph-level
    properties stay on the host paragraph and each run starts at *base_range*, copying only
    character properties that differ from the host run. Offset painting avoids run-by-run
    insertion bookkeeping, and failures here leave plain text intact instead of corrupting the
    scratch copy.
    """
    if base_range is not None:
        para_start = base_range
    else:
        def paragraph_start() -> tuple[Any, Any]:
            # The copy always appends, so the paragraph just written is the one at the document end.
            para_cursor = temp_text.createTextCursor()
            para_cursor.gotoEnd(False)
            para_cursor.gotoStartOfParagraph(False)
            return para_cursor, para_cursor.getStart()

        got = best_effort(paragraph_start, "paint_direct_formatting: paragraph start skipped")
        if got is None:
            return
        para_cursor, para_start = got

        def paint_paragraph() -> bool:
            para_cursor.gotoEndOfParagraph(True)
            _copy_properties(para, para_cursor, _PAINTED_PARA_PROPERTIES, style)
            return True

        # Must run before any run hint exists, otherwise SwTextNode::SetAttr sees CharFormat hints
        # and stores paragraph-level Char* as run hints instead of paragraph attributes. Para*
        # refusal is logged and the Char* loop still runs so direct character formatting is not
        # dropped for the entire copied range.
        best_effort(paint_paragraph, "paint_direct_formatting: paragraph properties skipped")

    offset = 0  # position within the visible (tracked-deletions removed) paragraph text
    for portion, chunk in portions:
        chunk_start, chunk_end = offset, offset + len(chunk)
        offset = chunk_end
        lo, hi = max(chunk_start, trim_start), min(chunk_end, trim_end)
        if lo >= hi:
            continue  # portion lies outside the requested range
        try:
            run = temp_text.createTextCursorByRange(para_start)
            run.goRight(lo - trim_start, False)
            run.goRight(hi - lo, True)
            if base_range is not None:
                _copy_properties(portion, run, _COPIED_CHAR_PROPERTIES, run)
            else:
                _copy_properties(portion, run, _RUN_ONLY_CHAR_PROPERTIES, style)
                # CharStyleName and HyperLinkURL are already on the run. A link
                # inherits blue and underline, so automatic CharColor (-1) and
                # underline 0 must be compared with the run, not the paragraph.
                _copy_properties(portion, run, _PARA_LEVEL_CHAR_PROPERTIES, run)
        except Exception:
            log.debug("paint_direct_formatting: portion skipped", exc_info=True)


_live_scratch_field_services_cache: frozenset[str] | None = None


def _live_scratch_field_services() -> frozenset[str]:
    """UNO field services restored by HEADER_FIELD_SPECS (kept live so header counts align)."""
    global _live_scratch_field_services_cache
    if _live_scratch_field_services_cache is None:
        # Cycle: html_export imports range_copy at module top.
        from .html_export import HEADER_FIELD_SPECS

        _live_scratch_field_services_cache = frozenset(spec.service for spec in HEADER_FIELD_SPECS.values())
    return _live_scratch_field_services_cache


_FIELD_MASTER_BY_SERVICE: dict[str, str] = {
    "com.sun.star.text.textfield.User": "com.sun.star.text.fieldmaster.User",
}
# Services whose UNO SwXTextField::attach rejects insertion without a TextFieldMaster.
_MASTER_REQUIRED_SERVICES = frozenset({
    "com.sun.star.text.textfield.User",
    "com.sun.star.text.textfield.InputUser",
    "com.sun.star.text.textfield.SetExpression",
    "com.sun.star.text.textfield.GetExpression",
    "com.sun.star.text.textfield.DDE",
    "com.sun.star.text.textfield.Database",
})

def _xref_href(source_name: str, source_kind: int, sequence_number: int) -> str:
    """Map a GetReference field to the ``#...`` href matching full-read output.

    Bookmark references (``source_kind == 2``) keep the real bookmark name because
    ``xhtml/body.xsl:3299`` writes bookmark ``id`` raw and ``xhtml_to_semantic_html``
    restores bookmark-ref ``href`` to match. Reference marks (0) and sequences (1)
    write sanitized ``id`` values via ``common/body.xsl``, so they pick either the
    LibreOffice 26.8+ ``sanitize-id`` form or the pre-26.8 17-character ``translate()``
    form according to the host version.
    """
    if not source_name:
        return ""
    if source_kind == 2:
        return "#" + source_name
    legacy = lo_version_below(26, 8)
    if source_kind == 1:
        return "#" + encode_xhtml_id(f"ref{source_name}{sequence_number}", legacy=legacy)
    if source_kind == 0:
        return "#" + encode_xhtml_id(source_name, legacy=legacy)
    return ""


def _apply_getref_link(cursor: Any, field: Any) -> None:
    """Paint the full-read anchor href for a scratch GetReference onto *cursor*."""
    source_name = uno_read(lambda: field.getPropertyValue("SourceName"), "")
    source_kind = uno_read(lambda: field.getPropertyValue("ReferenceFieldSource"), -1)
    sequence_number = uno_read(lambda: field.getPropertyValue("SequenceNumber"), 0)
    href = _xref_href(source_name, source_kind, sequence_number)
    if href:
        best_effort(
            lambda: cursor.setPropertyValue("HyperLinkURL", href),
            "_apply_getref_link: set GetReference hyperlink failed",
        )


@dataclass
class ScratchFieldBatch:
    """Deferred refresh and presentation checks for fields copied into a scratch document.

    Pass one batch to every copy into the same scratch document and call ``finish`` once
    after the last copy, so the document is refreshed once per read.
    """

    pending_checks: list[tuple[Any, Any, Any]] = field(default_factory=list)
    # Entries in pending_checks always trigger refresh; this flag covers live DocInfo fields.
    needs_refresh: bool = False

    def finish(self, dest_doc: Any) -> int:
        """Refresh scratch fields once and replace any non-live clone whose text changed.

        Returns the number of fields replaced/removed because their scratch presentation
        differed from the source field's presentation.
        """
        if not self.needs_refresh and not self.pending_checks:
            return 0
        best_effort(lambda: dest_doc.getTextFields().refresh(), "ScratchFieldBatch.finish: refresh failed")
        replaced = 0
        for field_text, new_field, src_field in self.pending_checks:
            src_pres = uno_read(lambda: src_field.getPresentation(False), "")
            new_pres = uno_read(lambda: new_field.getPresentation(False), "")
            if new_pres != src_pres:
                if src_pres:
                    best_effort(
                        lambda: field_text.insertString(new_field.getAnchor(), src_pres, True),
                        "ScratchFieldBatch.finish: restore presentation failed",
                    )
                else:
                    best_effort(
                        lambda: field_text.removeTextContent(new_field),
                        "ScratchFieldBatch.finish: remove mismatched field failed",
                    )
                replaced += 1
        return replaced


def _sync_doc_properties(src_doc: Any, dest_doc: Any) -> None:
    """Copy standard and user-defined DocumentProperties once into a scratch doc."""
    if src_doc is None or src_doc is dest_doc:
        return
    doc_id = id(dest_doc)
    if doc_id in _synced_scratch_doc_props:
        return
    _synced_scratch_doc_props.add(doc_id)
    try:
        src_dp = src_doc.getDocumentProperties()
        dest_dp = dest_doc.getDocumentProperties()
    except Exception as exc:
        reraise_if_disposed(exc)
        return
    if src_dp is None or dest_dp is None:
        return
    for attr, get_val in (
        ("Title", lambda dp: dp.Title),
        ("Subject", lambda dp: dp.Subject),
        ("Description", lambda dp: dp.Description),
        ("Author", lambda dp: dp.Author),
        ("ModifiedBy", lambda dp: dp.ModifiedBy),
        ("PrintedBy", lambda dp: dp.PrintedBy),
        ("Keywords", lambda dp: dp.Keywords),
        ("CreationDate", lambda dp: dp.CreationDate),
        ("ModificationDate", lambda dp: dp.ModificationDate),
        ("PrintDate", lambda dp: dp.PrintDate),
        ("EditingCycles", lambda dp: dp.EditingCycles),
        ("EditingDuration", lambda dp: dp.EditingDuration),
        ("TemplateName", lambda dp: dp.TemplateName),
    ):
        try:
            setattr(dest_dp, attr, get_val(src_dp))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("_sync_doc_properties: skipped %s: %s", attr, exc)
    try:
        src_udp = src_dp.getUserDefinedProperties()
        dest_udp = dest_dp.getUserDefinedProperties()
        dest_info = dest_udp.getPropertySetInfo()
        for prop in src_udp.getPropertySetInfo().getProperties():
            val = src_udp.getPropertyValue(prop.Name)
            if dest_info.hasPropertyByName(prop.Name):
                dest_udp.setPropertyValue(prop.Name, val)
            else:
                dest_udp.addProperty(prop.Name, 0, val)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("_sync_doc_properties: user-defined properties skipped: %s", exc)


def _attach_field_master(
    src_doc: Any,
    dest_doc: Any,
    svc: str,
    src_field: Any,
    new_field: Any,
) -> bool:
    """Attach the matching TextFieldMaster onto *new_field* when *svc* requires one."""
    if svc not in _MASTER_REQUIRED_SERVICES:
        return True
    src_master = uno_read(lambda: src_field.getTextFieldMaster(), None)
    if src_master is None:
        return False
    try:
        if src_doc is None or dest_doc is src_doc:
            new_field.attachTextFieldMaster(src_master)
            return True
        master_svc = _FIELD_MASTER_BY_SERVICE.get(svc)
        if master_svc is None:
            return False
        master_name = src_master.getPropertyValue("Name")
        masters = dest_doc.getTextFieldMasters()
        key = f"{master_svc}.{master_name}"
        if masters.hasByName(key):
            dest_master = masters.getByName(key)
        else:
            dest_master = dest_doc.createInstance(master_svc)
            dest_master.setPropertyValue("Name", master_name)
            # On User field masters, setting Value overwrites string Content with "0"
            # (SwUserFieldType::PutValue FIELD_PROP_DOUBLE, sw/source/core/fields/usrfld.cxx:376-384).
            # Copy IsExpression first and pick Content vs Value accordingly.
            is_expr = uno_read(lambda: bool(src_master.getPropertyValue("IsExpression")), False)
            try:
                dest_master.setPropertyValue("IsExpression", is_expr)
            except Exception as exc:
                reraise_if_disposed(exc)
            value_prop = "Value" if is_expr else "Content"
            try:
                dest_master.setPropertyValue(value_prop, src_master.getPropertyValue(value_prop))
            except Exception as exc:
                reraise_if_disposed(exc)
                log.debug("_attach_field_master: skip %s: %s", value_prop, exc)
        new_field.attachTextFieldMaster(dest_master)
        return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("_attach_field_master failed for %s: %s", svc, exc)
        return False


def field_presentation(src_field: Any, fallback: str = "") -> str:
    pres = uno_read(lambda: src_field.getPresentation(False), "")
    return pres if pres else fallback


# Property tuple shared by copy_field_into and field_restore snapshots so both paths
# preserve the same User and GetReference field properties.
FLAT_FIELD_PROPS: dict[str, tuple[str, ...]] = {
    "com.sun.star.text.textfield.User": ("NumberFormat", "IsShowFormula", "IsFixedLanguage"),
    "com.sun.star.text.textfield.GetReference": (
        "SourceName",
        "ReferenceFieldSource",
        "ReferenceFieldPart",
        "SequenceNumber",
        "ReferenceFieldFlags",
        "ReferenceFieldLanguage",
    ),
}


def copy_field_into(
    dest_doc: Any,
    dest_text: Any,
    dest_cursor: Any,
    src_field: Any,
    *,
    src_doc: Any = None,
    absorb: bool = False,
    scratch_batch: ScratchFieldBatch | None = None,
    created_out: list[Any] | None = None,
) -> bool:
    """Recreate *src_field* in *dest_doc* (used for scratch reads, cells, and page-style clones).

    In a scratch document (``src_doc is not None and dest_doc is not src_doc``),
    cross-references cannot resolve targets in the source document and would render
    an error; this helper returns False so callers emit the live presentation text
    instead. Standard/custom ``DocumentProperties`` and User field masters are synced
    into scratch documents so DocInfo and User fields keep their values. Scratch
    copies require *scratch_batch* so verification and refresh run once via
    ``ScratchFieldBatch.finish``.
    """
    svc = uno_read(lambda: textfield_service_name(src_field), FAILED)
    if svc is FAILED or not svc:
        return False
    is_scratch = src_doc is not None and dest_doc is not src_doc
    if is_scratch and svc == "com.sun.star.text.textfield.GetReference":
        return False
    if is_scratch and svc.startswith("com.sun.star.text.textfield.docinfo."):
        _sync_doc_properties(src_doc, dest_doc)
    new_field = uno_read(lambda: dest_doc.createInstance(svc), FAILED)
    if new_field is FAILED:
        return False
    if not _attach_field_master(src_doc, dest_doc, svc, src_field, new_field):
        return False
    # Page-style clones copy header/footer fields through this helper
    # (test_copy_page_style_clones_next_page_number_and_roman). Offset must be
    # in this tuple: without it a NEXT page-number field with Offset 1 is cloned
    # as Offset 0. Properties the service does not have fail the try/except below
    # and are skipped.
    props: tuple[str, ...] = (
        "NumberingType",
        "SubType",
        "Offset",
        "IsDate",
        "IsFixed",
        "Format",
        "FileFormat",
        "ChapterFormat",
        "Level",
        "FullName",
    )
    if svc in (
        "com.sun.star.text.textfield.Input",
        "com.sun.star.text.textfield.SetExpression",
        "com.sun.star.text.textfield.GetExpression",
    ):
        # Input, SetExpression, and GetExpression store their displayed text, formula,
        # or variable name in Content (and prompt in Hint); other services such as
        # TableFormula use Content for formulas that are deliberately left alone.
        props += ("Content", "Hint")
        if svc != "com.sun.star.text.textfield.Input":
            props += ("NumberFormat", "IsVisible", "IsShowFormula")
    elif svc in FLAT_FIELD_PROPS:
        # User field formatting lives on the field itself, not on the master
        # (aUserFieldPropMap, sw/source/core/unocore/unomap.cxx:748-754; SwUserField::QueryValue,
        # sw/source/core/fields/usrfld.cxx:121-138). IsVisible is applied after insertTextContent
        # below because SwXTextField::attach (unofield.cxx:1614-1615) inverts pre-attach bBool1
        # (setting IsVisible=True before attach makes the field SwUserType::Invisible).
        props += FLAT_FIELD_PROPS[svc]
    elif svc == "com.sun.star.text.textfield.docinfo.Custom":
        props += ("Name",)

    if uno_read(lambda: bool(src_field.getPropertyValue("IsFixed")), False):
        if svc == "com.sun.star.text.textfield.DateTime" or (
            svc.startswith("com.sun.star.text.textfield.docinfo.") and svc.endswith("DateTime")
        ):
            props += ("DateTimeValue",)
        elif svc == "com.sun.star.text.textfield.Author":
            # Author Content and CurrentPresentation both map to FIELD_PROP_PAR1 (unomap.cxx:830-832).
            props += ("Content",)
        elif svc == "com.sun.star.text.textfield.FileName" or svc.startswith("com.sun.star.text.textfield.docinfo."):
            props += ("CurrentPresentation",)
    for prop in props:
        try:
            new_field.setPropertyValue(prop, src_field.getPropertyValue(prop))
        except Exception as e:
            log.debug("copy_field_into failed to set property %r: %s", prop, e)

    old_text = uno_read(lambda: dest_cursor.getString(), "") if absorb else ""

    def insert() -> bool:
        dest_text.insertTextContent(dest_cursor, new_field, absorb)
        return True

    if not best_effort(insert, "copy_field_into failed", False):
        # SwXText::insertTextContent with absorb=True deletes the selection before
        # attach() finishes; restore old_text if attach fails so visible text is not lost.
        if absorb and old_text and not uno_read(lambda: dest_cursor.getString(), ""):
            best_effort(lambda: dest_cursor.setString(old_text), "copy_field_into: restore absorbed text failed")
        return False

    if svc == "com.sun.star.text.textfield.User":
        # Apply IsVisible post-attach via SwUserField::PutValue (usrfld.cxx:144-149), avoiding
        # the pre-attach bBool1 inversion in SwXTextField::attach (unofield.cxx:1614-1615).
        if uno_read(lambda: src_field.getPropertyValue("IsVisible"), True) is False:
            best_effort(
                lambda: new_field.setPropertyValue("IsVisible", False),
                "copy_field_into: set User IsVisible failed",
            )

    if is_scratch:
        if scratch_batch is None:
            raise ValueError("copy_field_into requires scratch_batch when copying into a scratch document")
        if svc not in _live_scratch_field_services():
            scratch_batch.pending_checks.append((dest_text, new_field, src_field))
        elif svc.startswith("com.sun.star.text.textfield.docinfo."):
            scratch_batch.needs_refresh = True
    if created_out is not None:
        created_out.append(new_field)
    return True


def _copy_footnote_into(
    dest_doc: Any,
    dest_text: Any,
    cursor: Any,
    portion: Any,
    chunk: str,
    deletions: TrackedDeletions,
    *,
    absorb: bool = False,
) -> bool:
    """Clone a Footnote or Endnote portion into *dest_doc* keeping its source label and visible body.

    The note body is copied as plain text on purpose: range and selection reads only
    need the note anchor span (not formatted note bodies) so write-back does not treat
    labels as ordinary body digits.
    """
    src_note = uno_read(lambda: portion.getPropertyValue("Footnote"), None)
    if src_note is None:
        return False
    svc = (
        "com.sun.star.text.Endnote"
        if supports_service(src_note, "com.sun.star.text.Endnote")
        else "com.sun.star.text.Footnote"
    )
    new_note = uno_read(lambda: dest_doc.createInstance(svc), FAILED)
    if new_note is FAILED:
        return False
    if chunk:
        best_effort(lambda: new_note.setLabel(chunk), "_copy_footnote_into: setLabel failed")

    def insert() -> bool:
        dest_text.insertTextContent(cursor, new_note, absorb)
        return True

    if not best_effort(insert, "_copy_footnote_into: insert failed", False):
        return False
    note_text = (
        deletions.visible_text(src_note)
        if deletions
        else uno_read(lambda: src_note.getString(), "")
    )
    if note_text:
        best_effort(lambda: new_note.setString(note_text), "_copy_footnote_into: setString failed")
    return True


def clone_graphics(
    host: Any,
    dest_doc: Any,
    dest_text: Any,
    cursor: Any,
    deletions: TrackedDeletions | None = None,
) -> int:
    """Clone the graphics anchored at *host* (a paragraph or a Frame portion) at *cursor*.

    A paragraph lists its AT_PARAGRAPH graphics, a Frame portion its AT_CHARACTER and
    AS_CHARACTER ones (``SwXParagraph`` / ``SwXTextPortion::createContentEnumeration``).
    When *deletions* is given, graphics that Accept All would remove are skipped.
    Returns how many cursor steps the clones take: one per AS_CHARACTER graphic.
    """
    steps = 0
    contents = uno_read(lambda: host.createContentEnumeration("com.sun.star.text.TextContent"), None)
    for shape in iter_elements(contents):
        if not is_graphic(shape):
            continue
        if deletions is not None and deletions.removes_anchored(shape):
            continue

        def clone_one() -> bool:
            clone = dest_doc.createInstance("com.sun.star.text.TextGraphicObject")
            for prop in ANCHORED_GRAPHIC_PROPS:
                try:
                    clone.setPropertyValue(prop, shape.getPropertyValue(prop))
                except Exception:
                    log.debug("clone_graphics: skip %s", prop)
            dest_text.insertTextContent(cursor, clone, False)
            # Keep the source name when unused in dest_doc so exported placeholders carry the
            # real name; a same-document clone (page-style copy) keeps its automatic name.
            name = shape.getName()
            if not dest_doc.getGraphicObjects().hasByName(name):
                best_effort(lambda: clone.setName(name), "clone_graphics: refused graphic name")
            return shape.getPropertyValue("AnchorType").value == "AS_CHARACTER"

        if best_effort(clone_one, "clone_graphics: skipped a graphic", False):
            steps += 1
    return steps


def clone_window_objects(
    src_doc: Any,
    para: Any,
    portions: list[tuple[Any, str]],
    dest_doc: Any,
    dest_text: Any,
    trim_start: int,
    trim_end: int,
    deletions: TrackedDeletions,
    *,
    base_range: Any = None,
    scratch_batch: ScratchFieldBatch,
) -> None:
    """Clone graphics, footnotes/endnotes, and fields in *para* fully inside ``[trim_start, trim_end]``.

    Runs after ``paint_direct_formatting`` so offset painting sees the plain visible
    string first. Replaces object slices last-to-first so inserting an AS_CHARACTER
    graphic, note, or field never shifts earlier character offsets. Graphics that
    Accept All would remove are skipped. When *base_range* is given, offsets start
    there instead of the start of the last paragraph.
    """
    items: list[tuple[int, int, str, Any, str]] = []
    offset = 0
    for portion, chunk in portions:
        chunk_end = offset + len(chunk)
        kind = uno_read(lambda: portion.getPropertyValue("TextPortionType"), "")
        if kind == "Frame" and not chunk:
            if trim_start <= offset <= trim_end:
                items.append((offset, offset, kind, portion, ""))
        elif kind in ("Footnote", "TextField") and trim_start <= offset and chunk_end <= trim_end:
            items.append((offset, chunk_end, kind, portion, chunk))
        offset = chunk_end

    def _base_cursor() -> Any:
        if base_range is not None:
            return dest_text.createTextCursorByRange(base_range)
        cur = dest_text.createTextCursor()
        cur.gotoEnd(False)
        cur.gotoStartOfParagraph(False)
        return cur

    for lo, hi, kind, portion, chunk in reversed(items):
        cursor = _base_cursor()
        if lo > trim_start:
            go_right(cursor, lo - trim_start, False)
        if kind == "Frame":
            clone_graphics(portion, dest_doc, dest_text, cursor, deletions)
        elif kind == "Footnote":
            if hi > lo:
                go_right(cursor, hi - lo, True)
            _copy_footnote_into(dest_doc, dest_text, cursor, portion, chunk, deletions, absorb=hi > lo)
        elif kind == "TextField":
            field = portion_field(portion)
            if field is None:
                continue
            if hi > lo:
                go_right(cursor, hi - lo, True)
            if uno_read(lambda: textfield_service_name(field), "") == "com.sun.star.text.textfield.GetReference":
                if hi > lo:
                    _apply_getref_link(cursor, field)
            else:
                copy_field_into(
                    dest_doc,
                    dest_text,
                    cursor,
                    field,
                    src_doc=src_doc,
                    absorb=hi > lo,
                    scratch_batch=scratch_batch,
                )

    if trim_start == 0:
        clone_graphics(para, dest_doc, dest_text, _base_cursor(), deletions)


BookmarkPortionKind = Literal["point", "start", "end"]


class BookmarkPortion(NamedTuple):
    """One bookmark portion in a paragraph: name, kind (point/start/end), and visible text offset."""

    name: str
    kind: BookmarkPortionKind
    offset: int


def bookmark_portion_kind(portion: Any) -> BookmarkPortionKind:
    """Classify a ``Bookmark`` text portion as ``'point'``, ``'start'``, or ``'end'``."""
    if uno_read(lambda: portion.getPropertyValue("IsCollapsed"), True):
        return "point"
    return "start" if uno_read(lambda: portion.getPropertyValue("IsStart"), True) else "end"


def iter_paragraph_bookmarks(
    para: Any,
    *,
    state: DeletionState | None = None,
    skip_deleted: bool = True,
) -> tuple[list[BookmarkPortion], int]:
    """Collect ``Bookmark`` portions in *para* with their visible character offsets and paragraph length.

    When *skip_deleted* is True, tracked deletions are skipped using *state* (or a fresh
    ``DeletionState``) so offsets match visible text.
    """
    enum = uno_read(lambda: para.createEnumeration(), None)
    if enum is None:
        return [], 0
    del_state = state if state is not None else DeletionState()
    marks: list[BookmarkPortion] = []
    offset = 0
    for portion, ptype in iter_portions(enum):
        if ptype is None:
            break
        if skip_deleted:
            if ptype == "Redline":
                del_state.apply_marker(portion)
                continue
            if del_state.in_delete:
                continue
        if ptype == "Bookmark":
            bm_obj = uno_read(lambda: portion.getPropertyValue("Bookmark"), None)
            name = uno_read(lambda: bm_obj.getName(), "") if bm_obj is not None else ""
            if name:
                marks.append(BookmarkPortion(name, bookmark_portion_kind(portion), offset))
            continue
        chunk = uno_read(lambda: portion.getString(), "")
        if chunk:
            offset += len(chunk)
    return marks, offset


def attach_bookmark(
    model: Any,
    bm_text: Any,
    start_range: Any,
    end_range: Any | None,
    name: str,
) -> bool:
    """Create and attach a bookmark named *name* at *start_range* (or spanning to *end_range*).

    ``SwXBookmark::attachToRangeEx`` (``sw/source/core/unocore/unobkm.cxx:210-220``) upgrades
    ``__RefHeading__`` and ``__RefNumPara__`` names back to cross-reference bookmarks when
    the attached PaM is collapsed at offset 0 or spans the whole paragraph.
    """
    bm = uno_read(lambda: model.createInstance("com.sun.star.text.Bookmark"), None)
    if bm is None:
        return False
    bm.setName(name)
    try:
        if end_range is None:
            bm_text.insertTextContent(start_range, bm, False)
        else:
            span = bm_text.createTextCursorByRange(start_range.getStart())
            span.gotoRange(end_range.getStart(), True)
            bm_text.insertTextContent(span, bm, True)
        return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("attach_bookmark: failed for %r", name, exc_info=True)
        return False


def clone_paragraph_bookmarks(
    para: Any,
    dest_doc: Any,
    dest_text: Any,
    trim_start: int,
    trim_end: int,
    *,
    opened_in_delete: bool = False,
    open_bookmarks: dict[str, Any] | None = None,
    base_range: Any = None,
) -> None:
    """Clone bookmarks in *para* whose start and end fall inside ``[trim_start, trim_end]``.

    Runs on the plain copied paragraph text before ``clone_window_objects`` replaces field or
    footnote runs, so visible character offsets match cursor steps 1:1. Passing *open_bookmarks*
    across paragraphs preserves multi-paragraph range bookmarks contained in the copied window;
    a bookmark that begins before or ends after the window is skipped rather than clipped.
    When *base_range* is given, offsets start there instead of the start of the last paragraph.
    """
    marks, _para_len = iter_paragraph_bookmarks(para, state=DeletionState(opened_in_delete))
    if not marks:
        return
    para_open: dict[str, int] = {}

    def _dest_at(rel: int) -> Any:
        if base_range is not None:
            cur = dest_text.createTextCursorByRange(base_range)
        else:
            cur = dest_text.createTextCursor()
            cur.gotoEnd(False)
            cur.gotoStartOfParagraph(False)
        if rel > 0:
            go_right(cur, rel, False)
        return cur

    def _clone(name: str, start_cur: Any, end_cur: Any | None) -> None:
        if uno_read(lambda: dest_doc.getBookmarks().hasByName(name), True) is True:
            return
        attach_bookmark(dest_doc, dest_text, start_cur, end_cur, name)

    for bm in marks:
        if bm.kind == "point":
            if trim_start <= bm.offset <= trim_end:
                _clone(bm.name, _dest_at(bm.offset - trim_start), None)
        elif bm.kind == "start":
            if trim_start <= bm.offset <= trim_end:
                para_open[bm.name] = bm.offset - trim_start
                if open_bookmarks is not None:
                    open_bookmarks[bm.name] = _dest_at(bm.offset - trim_start)
        else:
            start_rel = para_open.pop(bm.name, None)
            cross_start = open_bookmarks.pop(bm.name, None) if open_bookmarks is not None else None
            if not (trim_start <= bm.offset <= trim_end):
                continue
            if start_rel is not None:
                _clone(bm.name, _dest_at(start_rel), _dest_at(bm.offset - trim_start))
            elif cross_start is not None:
                _clone(bm.name, cross_start, _dest_at(bm.offset - trim_start))


def iter_nested_texts(doc: Any, text_obj: Any, state: DeletionState) -> Iterator[Any]:
    """Yield *text_obj* and recursively every cell XText inside its live tables.

    *state* is the tracked-deletion state at the start of *text_obj*; struck tables
    (``table_is_struck``) are skipped. Walks down from *text_obj* because a table's
    ``getAnchor().getText()`` is None.
    """
    yield text_obj
    enum = uno_read(lambda: text_obj.createEnumeration(), None)
    for el in iter_elements(enum):
        if not supports_service(el, "com.sun.star.text.TextTable"):
            for _unused in visible_portions(el, state=state):
                pass  # advances state past this paragraph's markers
            continue
        if table_is_struck(doc, el, state):
            continue
        cell_names: tuple[str, ...] = uno_read(lambda: el.getCellNames(), ())
        for cell_name in cell_names:
            cell = uno_read(lambda: el.getCellByName(cell_name), None)
            if cell is not None:
                yield from iter_nested_texts(doc, cell, DeletionState())


def shape_name(shape: Any) -> str:
    """The shape's name, or ``"unnamed"``."""
    text = uno_read(shape.getName, "").strip()
    return text or "unnamed"


def is_graphic(shape: Any) -> bool:
    """True for a Writer picture, the one anchored object header and footer HTML carries."""
    return supports_service(shape, "com.sun.star.text.TextGraphicObject")


def region_shapes(
    doc: Any,
    text_obj: Any,
) -> tuple[list[tuple[Any, Any]], bool]:
    """Return ``(live_shapes, has_struck)`` for shapes anchored in *text_obj* or its live tables.

    Snapshots shapes from the draw page first so copy's insertTextContent does
    not mutate the list being iterated. A read failure raises and each caller
    decides its fallback. The draw page gives the stacking order, but it lists a header
    or footer shape once per page that shows it. The extra entries of a drawing shape are
    copies that go away when the layout changes (``SwDrawVirtObj::AddToDrawingPage``,
    sw/source/core/draw/dcontact.cxx), so only shapes the text itself lists are returned.
    Shapes that Accept All would remove are left out of *live_shapes* and set *has_struck*.
    """
    draw_page = doc.getDrawPage()
    # Every shape, with no cap: header and footer writes delete what is not reported here.
    shapes = [draw_page.getByIndex(i) for i in range(draw_page.getCount())]
    if not shapes:
        return [], False
    deletions = TrackedDeletions(doc)
    texts = list(iter_nested_texts(doc, text_obj, deletions.state_at(text_obj)))
    anchored = [shape for text in texts for shape in anchored_shapes(text)]
    out: list[tuple[Any, Any]] = []
    struck = False
    for shape in shapes:
        at = next((i for i, other in enumerate(anchored) if uno_same(shape, other)), None)
        if at is None:
            continue
        del anchored[at]
        if deletions.removes_anchored(shape):
            struck = True
        else:
            out.append((shape, shape.getAnchor()))
    return out, struck


def _copy_visible_portions(
    para: Any,
    dest_doc: Any,
    dest_text: Any,
    cursor: Any,
    math_records: list[tuple[str, str, bool]] | None,
    *,
    in_cell: bool,
    state: DeletionState,
    deletions: TrackedDeletions,
    src_doc: Any = None,
    link_getref: bool = True,
    scratch_batch: ScratchFieldBatch | None = None,
    allow_display: bool = True,
) -> list[tuple[Any, str]]:
    """Copy visible portions of *para* at *cursor*.

    Tracked deletions are left out. Returns ``(portion, text)`` pairs where
    ``len(text)`` is the portion's cursor steps in the destination. Cells paint
    each run as they go.
    """
    portions = list(visible_portions(para, abort_on_portion_error=True, state=state, deletions=deletions))
    para_display = allow_display and math_records is not None and is_display_formula_paragraph(para, portions)
    copied: list[tuple[Any, str]] = []
    for portion, chunk in portions:
        kind = portion.getPropertyValue("TextPortionType")
        if kind == "TextField":
            field = portion_field(portion)
            if field is None:
                continue
            # A field is one cursor step in the destination text regardless of its rendered text.
            if copy_field_into(
                dest_doc,
                dest_text,
                cursor,
                field,
                src_doc=src_doc,
                scratch_batch=scratch_batch,
            ):
                if in_cell:
                    # A field has no text run to carry its size.
                    _paint_field(portion, dest_text, cursor)
                copied.append((portion, OBJECT_REPLACEMENT))
            else:
                pres = field_presentation(field, chunk)
                if pres:
                    start = cursor.getStart() if link_getref else None
                    if in_cell:
                        copy_text_run(portion, dest_text, cursor, pres)
                    else:
                        dest_text.insertString(cursor, pres, False)
                    if (
                        link_getref
                        and start is not None
                        and src_doc is not None
                        and dest_doc is not src_doc
                        and uno_read(lambda: textfield_service_name(field), "") == "com.sun.star.text.textfield.GetReference"
                    ):
                        run = dest_text.createTextCursorByRange(start)
                        run.gotoRange(cursor.getEnd(), True)
                        _apply_getref_link(run, field)
                    copied.append((portion, pres))
        elif kind == "Footnote":
            if _copy_footnote_into(dest_doc, dest_text, cursor, portion, chunk, deletions):
                copied.append((portion, OBJECT_REPLACEMENT))
            elif chunk:
                if in_cell:
                    copy_text_run(portion, dest_text, cursor, chunk)
                else:
                    dest_text.insertString(cursor, chunk, False)
                copied.append((portion, chunk))
        elif kind == "Text":
            if in_cell:
                copy_text_run(portion, dest_text, cursor, chunk)
            else:
                dest_text.insertString(cursor, chunk, False)
            copied.append((portion, chunk))
        else:
            text = _copy_math_or_text(
                portion, dest_text, cursor, math_records, display_block=para_display
            )
            if not text and kind == "Frame":
                text = OBJECT_REPLACEMENT * clone_graphics(portion, dest_doc, dest_text, cursor, deletions)
            if text:
                copied.append((portion, text))
    return copied


def _copy_cell_xtext(
    src_doc: Any,
    src_cell: Any,
    dest_doc: Any,
    dest_cell: Any,
    deletions: TrackedDeletions,
    math_records: list[tuple[str, str, bool]] | None = None,
    *,
    mark_struck: bool = False,
    link_getref: bool = True,
    scratch_batch: ScratchFieldBatch | None = None,
) -> None:
    """Copy one table cell: text, fields, and graphics.

    Only the HTML export scratch copy sets *mark_struck*: page-style clones use
    this function to write into live documents, where the marker would stay as text.
    """
    # Fresh cell; setString cannot fail here.
    dest_cell.setString("")
    dest_cursor = dest_cell.createTextCursor()
    dest_cursor.gotoStart(False)
    try:
        para_enum = src_cell.createEnumeration()
    except Exception:
        dest_cell.setString(src_cell.getString())
        return
    state = DeletionState()
    fresh = True
    prev_outline = False
    host_math_start = len(math_records) if math_records is not None else 0
    for para in iter_elements(para_enum):
        is_table = supports_service(para, "com.sun.star.text.TextTable")
        if is_table and table_is_struck(src_doc, para, state):
            continue
        opened, merged_break = state.begin_paragraph()
        merged = not is_table and not fresh and merged_break
        if not merged and math_records is not None:
            host_math_start = len(math_records)
        if not fresh and not merged:
            begin_next_paragraph(dest_cell, dest_cursor)
            if prev_outline:
                # A paragraph break copies the previous paragraph's direct OutlineLevel.
                best_effort(
                    lambda: dest_cursor.setPropertyValue("OutlineLevel", 0),
                    "_copy_cell_xtext: clear OutlineLevel failed",
                )
                prev_outline = False
        fresh = is_table
        if fresh:
            # Recreate the nested table inside dest_cell (same walk as body copy_table).
            copy_table(
                src_doc,
                para,
                dest_doc,
                dest_cell,
                dest_cursor,
                deletions,
                math_records,
                mark_struck=mark_struck,
                link_getref=link_getref,
                scratch_batch=scratch_batch,
            )
            continue
        # Scratch export only (see docstring): page-style clones write into live documents.
        if mark_struck and not merged:
            level = uno_read(lambda: para.getPropertyValue("OutlineLevel"), 0)
            if level > 0 and not is_list_rule(uno_read(lambda: para.getPropertyValue("NumberingStyleName"), "")):
                # Preserve cell outline level so scratch-copy XHTML emits <hN> matching full reads.
                best_effort(
                    lambda: dest_cursor.setPropertyValue("OutlineLevel", level),
                    "_copy_cell_xtext: set OutlineLevel failed",
                )
                prev_outline = True
        # Blank lines and fields have no text run to carry their size.
        if not merged:
            _copy_properties(para, dest_cursor, _PARA_LEVEL_CHAR_PROPERTIES, dest_cursor)
        part_copied = _copy_visible_portions(
            para,
            dest_doc,
            dest_cell,
            dest_cursor,
            math_records,
            in_cell=True,
            state=state,
            deletions=deletions,
            src_doc=src_doc,
            link_getref=link_getref,
            scratch_batch=scratch_batch,
            allow_display=not merged,
        )
        state.end_paragraph(merged)
        if merged and math_records is not None and has_visible_non_math_text(part_copied):
            demote_display(math_records, host_math_start)
        dest_cursor.gotoEnd(False)
        if mark_struck and not merged and state.strikes_paragraph(para, opened):
            dest_cell.insertString(dest_cursor, DELETED_MARK, False)
        clone_graphics(para, dest_doc, dest_cell, dest_cursor, deletions)


def writer_cell_position(name: str) -> tuple[int, int] | None:
    """Parse a Writer cell name the way ``SwXTextTable::GetCellPosition`` does.

    Writer letters are base 52 (A–Z, a–z, then AA…). Spreadsheet ``parse_a1``
    uppercases and treats AA as column 26; do not use it here. This parser is
    for the delete-guard / HTML-copy band only — not to rebuild a read matrix.

    LibreOffice: ``sw/source/core/unocore/unotbl.cxx`` ``GetCellPosition``.
    Row is ``o3tl::toInt32`` on the substring from the first digit — that
    parse stops at the first non-digit, so split-cell ``A1.1.1`` is row 0
    (same band as ``A1``). ``int()`` on the whole tail would raise.

    Lives here because LibrePy ships ``range_copy`` and not
    ``specialized.tables``.
    """
    if not name:
        return None
    n_len = len(name)
    n_row_pos = 0
    while n_row_pos < n_len:
        ch = name[n_row_pos]
        if "0" <= ch <= "9":
            break
        n_row_pos += 1
    if n_row_pos <= 0 or n_row_pos >= n_len:
        return None
    n_col_idx = 0
    for i in range(n_row_pos):
        n_col_idx *= 52
        if i < n_row_pos - 1:
            n_col_idx += 1
        c_char = name[i]
        if "A" <= c_char <= "Z":
            n_col_idx += ord(c_char) - ord("A")
        elif "a" <= c_char <= "z":
            n_col_idx += 26 + ord(c_char) - ord("a")
        else:
            return None
    n_digits_end = n_row_pos
    while n_digits_end < n_len and "0" <= name[n_digits_end] <= "9":
        n_digits_end += 1
    n_row = int(name[n_row_pos:n_digits_end]) - 1
    if n_row < 0:
        return None
    return n_col_idx, n_row


def _writer_table_copy_layout(table: Any) -> tuple[int, int, list[str]]:
    """Dest initialize size and named cells so HTML copy does not drop D2.

    Dest rows/cols are the max of ``getRows()``/``getColumns()`` and the Writer
    name coordinates. Split-cell suffixes (``A1.1.1``) map to the parent box
    and must not inflate dest size. The parser is not used to rebuild a
    read-path matrix.
    """
    rows, cols = uno_read(lambda: (int(table.getRows().getCount()), int(table.getColumns().getCount())), (0, 0))
    names: list[str] = uno_read(lambda: list(table.getCellNames()), [])
    max_row = max(rows - 1, 0)
    max_col = max(cols - 1, 0)
    for cell_name in names:
        pos = writer_cell_position(cell_name)
        if pos is None:
            continue
        col_idx, row_idx = pos
        if col_idx > max_col:
            max_col = col_idx
        if row_idx > max_row:
            max_row = row_idx
    return max_row + 1, max_col + 1, names


def writer_cell_name(col_idx: int, row_idx: int) -> str:
    """Format a 0-based ``(col_idx, row_idx)`` as a Writer base-52 cell name (inverse of ``writer_cell_position``)."""
    chars: list[str] = []
    n = col_idx
    while True:
        rem = n % 52
        chars.append(chr(ord("A") + rem) if rem < 26 else chr(ord("a") + rem - 26))
        n = n // 52 - 1
        if n < 0:
            break
    return f"{''.join(reversed(chars))}{row_idx + 1}"


# Writer treats column edges within COLFUZZY = 20 twips as one column
# (sw/source/filter/inc/wrtswtbl.hxx:42,191). TextTable.Width is in 1/100 mm
# (1 in = 1440 twips = 2540 hundredths-mm); fall back to 6.5 in (16510) when
# Width is unavailable or zero.
_COLFUZZY_HMM = 20 * 2540 / 1440
_DEFAULT_TABLE_WIDTH_HMM = 16510


def _table_merge_plan(
    table: Any,
    n_rows: int,
    names: list[str],
) -> tuple[int, list[int], int, list[tuple[int, int, int, int]]] | None:
    """Compute ``(n_grid_cols, x_grid, rel_sum, merges)`` for *table*, or None when no merge replay applies.

    Each merge is ``(r0, c0, r1, c1)`` in inclusive atomic-grid coordinates derived from
    every row's ``TableColumnSeparators`` and each live cell's ``RowSpan``. Returns None
    for plain unmerged grids, old-model split cells (names containing ``'.'``), or tables
    whose separator metadata cannot be read.
    """
    if not names or n_rows <= 0 or any("." in n for n in names):
        return None
    try:
        rel_sum = int(table.getPropertyValue("TableColumnRelativeSum"))
        if rel_sum <= 0:
            return None
        rows_obj = table.getRows()
        if int(rows_obj.getCount()) != n_rows:
            return None
        row_edges: list[list[int]] = []
        all_edges: list[int] = [0, rel_sum]
        for r in range(n_rows):
            seps = rows_obj.getByIndex(r).getPropertyValue("TableColumnSeparators")
            edges = [0, *(int(s.Position) for s in seps), rel_sum]
            row_edges.append(edges)
            all_edges.extend(edges)
    except Exception as exc:
        reraise_if_disposed(exc)
        return None

    width_hmm = uno_read(lambda: int(table.getPropertyValue("Width")), 0)
    if width_hmm <= 0:
        width_hmm = _DEFAULT_TABLE_WIDTH_HMM
    # Match Writer's COLFUZZY (20 twips, wrtswtbl.hxx:42,191) in relative separator units.
    tol = max(2, round(_COLFUZZY_HMM * rel_sum / width_hmm))

    all_edges.sort()
    x_grid: list[int] = [all_edges[0]]
    for x in all_edges[1:]:
        if x - x_grid[-1] > tol:
            x_grid.append(x)
    n_grid_cols = len(x_grid) - 1
    if n_grid_cols <= 0:
        return None

    def _snap(val: int) -> int:
        return min(range(len(x_grid)), key=lambda i: abs(x_grid[i] - val))

    merges: list[tuple[int, int, int, int]] = []
    for cell_name in names:
        pos = writer_cell_position(cell_name)
        if pos is None:
            continue
        box_idx, r0 = pos
        if r0 >= n_rows or box_idx + 1 >= len(row_edges[r0]):
            return None
        c0 = _snap(row_edges[r0][box_idx])
        c1 = max(c0, _snap(row_edges[r0][box_idx + 1]) - 1)
        row_span = max(1, uno_read(lambda: int(table.getCellByName(cell_name).getPropertyValue("RowSpan")), 1))
        r1 = min(n_rows - 1, r0 + row_span - 1)
        if r1 > r0 or c1 > c0:
            merges.append((r0, c0, r1, c1))
    if not merges:
        return None
    return n_grid_cols, x_grid, rel_sum, merges


def set_table_column_separators(target: Any, seps: Sequence[Any]) -> None:
    """Write ``TableColumnSeparators`` as a typed UNO sequence.

    ``lcl_SetTableSeparators`` (``sw/source/core/unocore/unotbl.cxx``) uses
    ``o3tl::tryAccess<uno::Sequence<text::TableColumnSeparator>>`` and silently
    drops the untyped ``[]any`` that a plain Python tuple produces.

    ``lcl_ProcessBoxSet`` (``sw/source/core/table/swtable.cxx:750-753``) truncates
    each separator delta toward zero in integer twips, which can leave a separator
    short on every rewrite at any table width. When a read-back differs from the
    requested positions, one second pass nudged by 1 relative unit closes that
    rounding gap.
    """
    typed = tuple(seps)
    uno.invoke(
        target,
        "setPropertyValue",
        cast("Any", ("TableColumnSeparators", uno_any("[]com.sun.star.text.TableColumnSeparator", typed))),
    )
    actual = target.getPropertyValue("TableColumnSeparators")
    if not actual or len(actual) != len(typed):
        return
    adjusted = []
    changed = False
    for idx, (want, got) in enumerate(zip(typed, actual)):
        pos = int(want.Position)
        got_pos = int(got.Position)
        if got_pos != pos:
            step = 1 if got_pos < pos else -1
            lo = int(typed[idx - 1].Position) + 1 if idx > 0 else 1
            hi = int(typed[idx + 1].Position) - 1 if idx + 1 < len(typed) else 9999
            cand = pos + step
            if lo <= cand <= hi:
                pos = cand
                changed = True
        sep: Any = uno.createUnoStruct("com.sun.star.text.TableColumnSeparator")
        sep.Position = pos
        sep.IsVisible = bool(want.IsVisible)
        adjusted.append(sep)
    if changed:
        uno.invoke(
            target,
            "setPropertyValue",
            cast("Any", ("TableColumnSeparators", uno_any("[]com.sun.star.text.TableColumnSeparator", tuple(adjusted)))),
        )


def _apply_table_merges(
    dest_table: Any,
    n_rows: int,
    n_grid_cols: int,
    x_grid: list[int],
    rel_sum: int,
    merges: list[tuple[int, int, int, int]],
) -> None:
    """Apply grid column widths and replay *merges* onto *dest_table*."""
    if n_grid_cols > 1:
        def _set_seps() -> None:
            dest_rel = int(dest_table.getPropertyValue("TableColumnRelativeSum"))
            if dest_rel <= 0:
                return
            seps = []
            for x in x_grid[1:-1]:
                sep: Any = uno.createUnoStruct("com.sun.star.text.TableColumnSeparator")
                sep.Position = round(x * dest_rel / rel_sum)
                sep.IsVisible = True
                seps.append(sep)
            set_table_column_separators(dest_table, seps)

        best_effort(_set_seps, "copy_table: set initial TableColumnSeparators failed")

    # Replay right-to-left, bottom-to-top, tracking each row's live box-to-grid map so
    # earlier merges never shift cell names needed by staggered merges.
    row_box_starts = [list(range(n_grid_cols)) for _idx in range(n_rows)]
    for r0, c0, r1, c1 in sorted(merges, key=lambda m: (-m[1], -m[0])):
        try:
            b0 = row_box_starts[r0].index(c0)
            b1 = row_box_starts[r1].index(c1)
            cur = dest_table.createCursorByCellName(writer_cell_name(b0, r0))
            if cur.gotoCellByName(writer_cell_name(b1, r1), True) and cur.mergeRange():
                for r in range(r0, r1 + 1):
                    row_box_starts[r] = [c for c in row_box_starts[r] if not (c0 < c <= c1)]
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("copy_table: merge (%d,%d)-(%d,%d) skipped: %s", r0, c0, r1, c1, exc)


def copy_table(
    src_doc: Any,
    src_table: Any,
    dest_doc: Any,
    dest_text: Any,
    dest_cursor: Any,
    deletions: TrackedDeletions,
    math_records: list[tuple[str, str, bool]] | None,
    *,
    mark_struck: bool = False,
    link_getref: bool = True,
    scratch_batch: ScratchFieldBatch | None = None,
) -> None:
    """Recreate *src_table* before *dest_cursor* in *dest_text*.

    *dest_cursor* must sit in an empty paragraph: Writer puts the table before
    it, and *dest_cursor* stays in that paragraph so the next paragraph fills it.
    *dest_text* is a cell when copying a nested TextTable; recursion through
    ``_copy_cell_xtext`` then copies inner cells (including further nests).

    Rebuilds the atomic column grid from ``TableColumnSeparators`` and replays
    horizontal/vertical merges from ``RowSpan`` before copying cells by
    ``getCellNames()``, so merged headers and irregular rows keep their column
    widths and ``colspan``/``rowspan`` layout in scratch reads and page-style
    clones. A table without a merge plan copies column widths from its first
    row's separators: ``lcl_GetTableSeparators``
    (``sw/source/core/unocore/unotbl.cxx``) returns no table-level value when a
    separator is hidden in some row, which slightly misaligned rows can cause.
    """
    dest_rows, dest_cols, names = _writer_table_copy_layout(src_table)
    merge_plan = _table_merge_plan(src_table, dest_rows, names)
    if merge_plan is not None:
        dest_cols = merge_plan[0]
    dest_table = dest_doc.createInstance("com.sun.star.text.TextTable")
    dest_table.initialize(dest_rows, dest_cols)
    dest_text.insertTextContent(dest_cursor, dest_table, False)
    if merge_plan is not None:
        n_grid_cols, x_grid, rel_sum, merges = merge_plan
        _apply_table_merges(dest_table, dest_rows, n_grid_cols, x_grid, rel_sum, merges)
    else:
        best_effort(
            lambda: set_table_column_separators(
                dest_table, src_table.getRows().getByIndex(0).getPropertyValue("TableColumnSeparators")
            ),
            "copy_table: set TableColumnSeparators failed",
        )
    # Table tools take the name the HTML carries; a clone inside the same document keeps its automatic name.
    name = src_table.getName()
    if not dest_doc.getTextTables().hasByName(name):
        best_effort(lambda: dest_table.setName(name), "copy_table: refused table name")
    if names:
        for cell_name in names:
            try:
                src_cell = src_table.getCellByName(cell_name)
                dest_cell = dest_table.getCellByName(cell_name)
            except Exception as exc:
                log.debug("copy_table: cell %s unreadable: %s", cell_name, exc)
                continue
            _copy_cell_xtext(
                src_doc,
                src_cell,
                dest_doc,
                dest_cell,
                deletions,
                math_records=math_records,
                mark_struck=mark_struck,
                link_getref=link_getref,
                scratch_batch=scratch_batch,
            )
    else:
        # No name list: walk by position, bounded by the first row's column count.
        for row in range(dest_rows):
            for col in range(dest_cols):
                try:
                    src_cell = src_table.getCellByPosition(col, row)
                    dest_cell = dest_table.getCellByPosition(col, row)
                except Exception as exc:
                    log.debug("copy_table: cell (%s,%s) unreadable: %s", col, row, exc)
                    continue
                _copy_cell_xtext(
                    src_doc,
                    src_cell,
                    dest_doc,
                    dest_cell,
                    deletions,
                    math_records=math_records,
                    mark_struck=mark_struck,
                    link_getref=link_getref,
                    scratch_batch=scratch_batch,
                )


def begin_next_paragraph(dest_text: Any, cursor: Any) -> None:
    """Step into the next paragraph when appending flow to *dest_text*.

    The cursor sits at the end of *dest_text*. insertControlCharacter leaves
    the cursor in front of the break, so without gotoNextParagraph the next run
    lands in the previous paragraph. SplitNode copies the previous paragraph's
    hard attributes onto the new one. A character style that covers an empty
    paragraph stays as an empty hint at the start of the new paragraph, and the
    next inserted text takes it (``SwTextNode::MoveTextAttr_To_AttrSet``,
    ``sw/source/core/txtnode/ndtxt.cxx:846``). Plain direct formatting such as
    size or bold is lifted onto that paragraph (``ndtxt.cxx:831-859``;
    ``SwTextNode::MakeNewTextNode``, ``ndtxt.cxx:3124-3126``). Resetting the
    copied character properties drops a trailing link's character style so
    later paragraphs, including empty ones, stay plain. A refused break is
    logged and the copy goes on: the text joins the previous paragraph rather
    than the whole copy failing.
    """
    try:
        dest_text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.gotoNextParagraph(False)
        cursor.setPropertiesToDefault(_COPIED_CHAR_PROPERTIES)
    except Exception as exc:
        log.debug("range copy: paragraph break failed: %s", exc)


@dataclass
class _Block:
    """One table or paragraph that Accept All leaves.

    A paragraph lists the source paragraphs a deletion joins, each with the deletion
    state at its start; a table has no *parts*. *element* gives the paragraph formatting.
    """

    element: Any
    parts: list[tuple[Any, DeletionState]]
    live: bool = True


def _accepted_blocks(doc: Any, text: Any, deletions: TrackedDeletions) -> list[_Block]:
    """Return the tables and joined/live paragraphs Accept All leaves in *text*."""
    state = deletions.state_at(text)
    blocks: list[_Block] = []
    struck = False
    for el in iter_elements(text.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            if not table_is_struck(doc, el, state):
                blocks.append(_Block(el, []))
            continue
        start = replace(state)
        state.saw_delete = False
        # Nothing is struck without deletions, so portions are only walked when some are pending.
        # List comprehension runs visible_portions to the end so state sees every redline marker.
        live = not deletions or any([True for _u in visible_portions(el, state=state, deletions=deletions)])
        if not (start.in_delete and blocks and blocks[-1].parts):
            blocks.append(_Block(el, [(el, start)], live))
            struck = start.in_delete or state.saw_delete
            continue
        # A paragraph that starts inside a deletion is joined to the one before it on Accept.
        block = blocks[-1]
        block.parts.append((el, start))
        struck = True
        if not block.live:
            # A wholly struck start keeps the later paragraph's formatting (sw_GetJoinFlags, docedt.cxx).
            block.element, block.live = el, live
    # Every recorded rewrite leaves a struck last paragraph. A copy of it would come back as live
    # text, so only a logo Accept keeps is carried, on the paragraph before it.
    if struck and len(blocks) > 1 and blocks[-1].parts and not blocks[-1].live and blocks[-2].parts:
        blocks[-2].parts.extend(blocks.pop().parts)
    return blocks


def copy_xtext_into_doc(
    src_doc: Any,
    src_text: Any,
    dest_doc: Any,
    math_records: list[tuple[str, str, bool]] | None = None,
) -> None:
    """Copy *src_text* (body, header, footer, cell) into *dest_doc*'s body without
    using a view transferable, leaving out tracked deletions.

    Does not select the live document or use a transferable, because that pattern
    corrupts the heap on the XHTML export that follows, and ``select()`` on
    ``HeaderText`` pastes nothing when the view is on the first page
    (``FirstIsShared=False``).

    Each copy gets its source paragraph style, and only values that differ from
    that style are copied. The style object used for the direct-formatting
    comparison is the source style, after the scratch document has that style.
    Without the style, the export would report ``Standard`` for a ``Header`` paragraph,
    and every inherited margin and font would come back as a hand-set ``data-lo-para``
    override (same rule as range export, see ``_copy_properties``).

    Paragraphs joined across a deletion are merged as Accept All does, blank
    struck paragraphs stay as blanks unless they are the trailing struck
    paragraph left by a recorded rewrite, and any surviving logo anchored to a
    dropped last paragraph moves to the preceding paragraph.
    """
    style_cache: dict[str, Any] = {}
    dest_text = dest_doc.getText()
    dest_text.setString("")
    dest_cursor = dest_text.createTextCursor()
    dest_cursor.gotoStart(False)
    deletions = TrackedDeletions(src_doc)
    scratch_batch = ScratchFieldBatch()
    fresh = True
    for block in _accepted_blocks(src_doc, src_text, deletions):
        if not fresh:
            begin_next_paragraph(dest_text, dest_cursor)
        el = block.element
        fresh = not block.parts
        if fresh:
            # Header/footer reads write HTML back through page_set_header_footer_text,
            # so GetReference stays plain text instead of turning into a hyperlink.
            copy_table(
                src_doc,
                el,
                dest_doc,
                dest_text,
                dest_cursor,
                deletions,
                math_records,
                link_getref=False,
                scratch_batch=scratch_batch,
            )
            continue
        style = None
        style_name = uno_read(lambda: el.getPropertyValue("ParaStyleName"), "")
        if apply_temp_para_style(dest_doc, dest_cursor, style_name, src_doc):
            style = source_style(src_doc, style_name, style_cache)
        # Insert unformatted, then paint: a run painted while it is the paragraph's only text
        # lands on the paragraph (SwTextNode::SetAttr), and text inserted after a painted run
        # takes its formatting (SwTextNode::Update).
        copied: list[tuple[Any, str]] = []
        host_math_start = len(math_records) if math_records is not None else 0
        for idx, (para, state) in enumerate(block.parts):
            part_copied = _copy_visible_portions(
                para,
                dest_doc,
                dest_text,
                dest_cursor,
                math_records,
                in_cell=False,
                state=state,
                deletions=deletions,
                src_doc=src_doc,
                # Header/footer reads keep GetReference as plain text so write-back does
                # not turn it into a hyperlink or trigger the post-anchor NBSP artefact.
                link_getref=False,
                scratch_batch=scratch_batch,
                allow_display=idx == 0,
            )
            if idx > 0 and math_records is not None and has_visible_non_math_text(part_copied):
                demote_display(math_records, host_math_start)
            copied += part_copied
            dest_cursor.gotoEnd(False)
        paint_direct_formatting(el, copied, dest_text, 0, sum(len(c) for _p, c in copied), style)
        dest_cursor.gotoEnd(False)
        for para, _state in block.parts:
            clone_graphics(para, dest_doc, dest_text, dest_cursor, deletions)
    scratch_batch.finish(dest_doc)


def copy_flow_into_xtext(doc: Any, src_text: Any, dest_text: Any) -> int:
    """Copy paragraphs, tables, fields, graphics, and direct char/para props inside *doc*.

    Used by page-style clone. Does not select the source, does not use the
    clipboard, and does not open a scratch Writer or run XHTML / flat ODF.
    Tracked deletions (including wholly struck paragraphs and graphics that Accept All
    removes) are left out. Returns how many fields were inserted.

    The walk copies inside the live document without selecting, clipboard transfer,
    or in-process XHTML/ODF export — that export path could corrupt soffice when
    header/footer content includes titled AT_PARAGRAPH graphics. Fields and direct
    formatting are preserved by the enumeration instead.
    """
    cursor = dest_text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    cursor.setString("")
    cursor.gotoStart(False)
    fields_copied = 0
    deletions = TrackedDeletions(doc)
    fresh = True
    for block in _accepted_blocks(doc, src_text, deletions):
        if not fresh:
            begin_next_paragraph(dest_text, cursor)
        el = block.element
        fresh = not block.parts
        if fresh:
            # copy_table also clones cell graphics.
            copy_table(doc, el, doc, dest_text, cursor, deletions, None)
            continue
        # Blank lines and fields have no text run to carry their size.
        _copy_properties(el, cursor, _PARA_LEVEL_CHAR_PROPERTIES, cursor)
        for para, state in block.parts:
            for portion, chunk in visible_portions(para, abort_on_portion_error=True, state=state, deletions=deletions):
                kind = portion.getPropertyValue("TextPortionType")
                if kind == "TextField":
                    field = portion_field(portion)
                    if field is None:
                        continue
                    copied = copy_field_into(doc, dest_text, cursor, field, src_doc=doc)
                    cursor.gotoEnd(False)
                    if copied:
                        fields_copied += 1
                        # A field has no text run to carry its size.
                        _paint_field(portion, dest_text, cursor)
                elif kind == "Frame":
                    clone_graphics(portion, doc, dest_text, cursor, deletions)
                    cursor.gotoEnd(False)
                elif kind == "Text":
                    if not chunk:
                        continue
                    copy_text_run(portion, dest_text, cursor, chunk)
        _copy_para_properties_to_end(dest_text, cursor, el)
        for para, _state in block.parts:
            clone_graphics(para, doc, dest_text, cursor, deletions)

    return fields_copied


def cells_all_tracked_deleted(cells: list[Any], doc: Any) -> bool:
    """True when *cells* hold something struck and no cell has visible text left."""
    deletions = TrackedDeletions(doc)
    struck = False
    for cell in cells:
        state = deletions.state_at(cell)
        if uno_read(lambda: get_string_without_tracked_deletions(cell, state).strip("\n"), True):
            return False
        # A struck image has no raw text, only its Delete marker. Nested cell text is raw text here.
        if state.saw_delete or uno_read(cell.getString, ""):
            struck = True
    return struck


def table_is_all_deleted(doc: Any, table: Any) -> bool:
    """True when every cell of *table* has lost all visible text (with something struck in it)."""
    names: list[str] = uno_read(lambda: list(table.getCellNames()), [])
    if not names:
        return False
    return cells_all_tracked_deleted([table.getCellByName(n) for n in names], doc)


def row_is_tracked(table: Any, idx: int) -> bool:
    """True when row *idx* of *table* was inserted or deleted as a tracked change.

    LibreOffice sets the row's ``HasTextChangesOnly`` false then, records one redline per
    cell, and on Accept or Reject keeps or removes the row by those redlines: an Insert
    that is the row's oldest redline makes it an insertion, struck text with nothing live
    left makes it a deletion (``SwTableLine::UpdateTextChangesOnly``,
    sw/source/core/table/swtable.cxx). The property is void on rows never tracked.
    """
    return table.getRows().getByIndex(idx).getPropertyValue("HasTextChangesOnly") is False


def tracked_row_of(text_range: Any) -> tuple[Any, int] | None:
    """(table, row index) when *text_range* starts in a cell of a tracked row (``row_is_tracked``).

    None outside a table, and for a range that is a table itself (no ``TextTable`` property).
    """
    table = uno_read(lambda: text_range.getPropertyValue("TextTable"), None)
    cell = uno_read(lambda: text_range.getPropertyValue("Cell"), None)
    if table is None or cell is None:
        return None
    pos = writer_cell_position(cell.CellName)
    if pos is None or not row_is_tracked(table, pos[1]):
        return None
    return table, pos[1]


def table_is_struck(doc: Any, table: Any, state: DeletionState) -> bool:
    """True when accepting the pending tracked changes removes *table*.

    Either the deletion open at the table (*state*) spans it, or every row is tracked
    (``row_is_tracked``) and ``table_is_all_deleted`` holds. The text check is on the whole
    table rather than row by row, which is enough for Delete Table because
    ``SwDoc::SetRowNotTracked`` puts a struck dummy character in each empty row. A table
    with only its cell texts struck keeps its rows untracked and survives Accept.
    """
    if state.in_delete:
        return True
    if not all(row_is_tracked(table, i) for i in range(table.getRows().getCount())):
        return False
    return table_is_all_deleted(doc, table)


GRAPHIC_LAYOUT_PROPS = (
    "HoriOrient", "HoriOrientPosition", "HoriOrientRelation",
    "VertOrient", "VertOrientPosition", "VertOrientRelation",
    "TextWrap", "SurroundContour", "SurroundAnchorOnly",
    "LeftMargin", "RightMargin", "TopMargin", "BottomMargin",
    "Title", "Description", "GraphicCrop", "Opaque",
)

# TextGraphicObject property list (shared with image_placeholders).
# The temp Writer does not offer every orient property; the per-property except
# is that miss, not a missing Graphic.
ANCHORED_GRAPHIC_PROPS = (
    "AnchorType", "Graphic", "Width", "Height",
    "HyperLinkURL", "HyperLinkName", "HyperLinkTarget",
) + GRAPHIC_LAYOUT_PROPS
