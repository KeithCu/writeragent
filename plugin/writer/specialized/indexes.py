# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""Writer document indexes (TOC, bibliography) — specialized indexes domain.

Bibliography v1 is an indexes overload, not ``domain=bibliography``. Cites are
``com.sun.star.text.textfield.Bibliography`` (a TextField), not index marks.
The reference table is ``index_create(kind="bibliography")``. After cite
changes, ``index_update_all`` refreshes that table. One TOC row is
``index_refresh_toc_entry`` / ``index_insert_toc_entry`` /
``index_delete_toc_entry``. Those three do not call ``update()`` and do not
edit neighboring rows. ``index_list_toc_entries`` reads the same index
paragraphs (visible text, Contents N level, HyperLinkURL) and also does not
call ``update()`` or export the document. ``index_update_all`` still rebuilds
a TOC and drops customized formatting. Outline ``HyperLinkURL`` on refresh goes through
``hyperlink_fixup``, which skips a title-only URL rewrite when the whole-span
write already set it. Insert sets ``#…|outline`` or ``#Name|table`` on the new
row only, cloning the sibling's link character styles and only its direct character formatting.
A table URL is the text table's name, not the visible title, so
refresh does not rewrite it.
"""

import logging
from typing import Any, Callable, cast

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import WriterCompoundUndo, next_agent_edit_undo_title
from plugin.doc.text_helpers import TrackedDeletions, iter_elements, iter_portions
from plugin.framework.errors import ToolExecutionError, make_tool_error, reraise_if_disposed, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, uno_any

from plugin.writer.recorded_edit import (
    commit_recorded_mutation,
    edit_is_recorded,
    flag_tracked,
    flag_tracked_delete,
    flag_untracked,
)
from plugin.writer.surgical_replace import collapsed_anchor
from plugin.writer.format_preserving_replace import replace_preserving_format
from plugin.writer.html_import import content_has_markup
from plugin.writer.hyperlink_fixup import (
    LINK_STYLE_PROPS,
    capture_outline_hyperlinks,
    hyperlink_fields,
    plan_outline_updates,
    public_hyperlink_reports,
    read_link_look,
    restore_links,
    write_link_look,
)
from plugin.writer.record_changes import INSERT_DELETE_REDLINES, is_recording_changes, range_has_redline, tracked_change_before_point
from plugin.writer.review_scan import document_has_tracked_insert_or_delete
from plugin.writer.specialized_base import (
    ToolWriterIndexBase,
    enum_param,
    index_error,
    target_params,
)
from ..match_location import LocationLabeler
from ..replace_refusals import CROSSES_DELETION_MESSAGE, replace_refusal
from ..search_find import find_literal_ranges
from ..search_options import LADDER_CASE_SENSITIVE_DESCRIPTION, parse_non_negative_int
from ..target_resolver import insert_at_target

log = logging.getLogger("writeragent.writer.specialized.indexes")

# Creation service → index_create kind. Prefer XDocumentIndex.getServiceName()
# when listing: bibliography tables implement SwXDocumentIndex (same as
# alphabetical), so getImplementationName() alone remaps them wrongly.
_INDEX_SERVICE_TO_KIND = {
    "com.sun.star.text.ContentIndex": "toc",
    "com.sun.star.text.DocumentIndex": "alphabetical",
    "com.sun.star.text.UserIndex": "user",
    "com.sun.star.text.IllustrationsIndex": "illustration",
    "com.sun.star.text.TableIndex": "table",
    "com.sun.star.text.ObjectIndex": "object",
    "com.sun.star.text.Bibliography": "bibliography",
}
_INDEX_KIND_TO_SERVICE = {kind: service for service, kind in _INDEX_SERVICE_TO_KIND.items()}

_EMPTY_INDEX_HINTS: dict[str, str] = {
    "toc": "headings (outline styles such as Heading 1-10)",
    "alphabetical": "alphabetical index marks (index_add_mark with kind='alphabetical')",
    "user": "user index marks (index_add_mark with kind='user')",
    "illustration": "captions in the '{category}' category",
    "table": "captions in the '{category}' category",
    "object": "embedded objects such as spreadsheets, charts, drawings or formulas (captions do not count)",
    "bibliography": "bibliography cites (index_add_mark with kind='bibliography')",
}

# The ObjectIndex source flags (offapi/com/sun/star/text/ObjectIndex.idl).
_OBJECT_INDEX_SOURCES = (
    "CreateFromStarCalc",
    "CreateFromStarChart",
    "CreateFromStarDraw",
    "CreateFromStarMath",
    "CreateFromOtherEmbeddedObjects",
)

# Fallback only. SwXDocumentIndex is shared by alphabetical *and* bibliography.
_INDEX_IMPL_TO_KIND = {
    "SwXContentIndex": "toc",
    "SwXDocumentIndex": "alphabetical",
    "SwXUserIndex": "user",
}


def _illustration_category(doc: Any) -> str:
    """Caption sequence a figure index should collect: "Figure", or "Illustration" when only that one is used."""
    masters = doc.getTextFieldMasters()

    def used(sequence: str) -> bool:
        name = "com.sun.star.text.fieldmaster.SetExpression." + sequence
        return masters.hasByName(name) and bool(masters.getByName(name).DependentTextFields)

    return "Illustration" if used("Illustration") and not used("Figure") else "Figure"


def _index_has_no_entries(index: Any) -> bool:
    """True when an inserted document index holds at most its title and no entries."""
    anchor = uno_read(index.getAnchor, None)
    if anchor is None:
        return False
    full = uno_read(anchor.getString, None)
    if not isinstance(full, str):
        return False
    hdr = uno_read(lambda: index.getPropertyValue("HeaderSection"), None)
    hdr_text = ""
    if hdr is not None:
        hdr_anchor = uno_read(hdr.getAnchor, None)
        raw_hdr = uno_read(hdr_anchor.getString, None) if hdr_anchor is not None else None
        if isinstance(raw_hdr, str):
            hdr_text = raw_hdr
    body = full[len(hdr_text):] if hdr_text and full.startswith(hdr_text) else full
    return not body.strip()


_EMPTY_PARAMETERS: dict[str, Any] = {"type": "object", "properties": {}, "required": []}

# Live LO (sw/source/core/fields/authfld.cxx aFieldNames). PropertyValue.Name is
# the pretty string, not IDENTIFIER. Type is BibiliographicType (IDL typo
# BIBILIOGRAPHIC_TYPE — one L missing, "Bibi…" not "Biblio…").
_BIB_FIELD_NAMES = (
    "Identifier",
    "BibiliographicType",
    "Address",
    "Annote",
    "Author",
    "Booktitle",
    "Chapter",
    "Edition",
    "Editor",
    "Howpublished",
    "Institution",
    "Journal",
    "Month",
    "Note",
    "Number",
    "Organizations",
    "Pages",
    "Publisher",
    "School",
    "Series",
    "Title",
    "Report_Type",
    "Volume",
    "Year",
    "URL",
    "Custom1",
    "Custom2",
    "Custom3",
    "Custom4",
    "Custom5",
    "ISBN",
    "LocalURL",
    "TargetType",
    "TargetURL",
)

def _bib_name_key(name: str) -> str:
    return name.replace("-", "_").replace("_", "").lower()


_BIB_FIELD_FOLDED = {
    **{_bib_name_key(name): name for name in _BIB_FIELD_NAMES},
    "bibliographictype": "BibiliographicType",
    "bibilographictype": "BibiliographicType",
}

# BibliographyDataType constants (book=1 matches Insert → Bibliographic Entry).
_BIB_TYPE_NAMES = {
    "article": 0,
    "book": 1,
    "booklet": 2,
    "conference": 3,
    "inbook": 4,
    "incollection": 5,
    "inproceedings": 6,
    "journal": 7,
    "manual": 8,
    "mastersthesis": 9,
    "misc": 10,
    "phdthesis": 11,
    "proceedings": 12,
    "techreport": 13,
    "unpublished": 14,
    "email": 15,
    "www": 16,
    "custom1": 17,
    "custom2": 18,
    "custom3": 19,
    "custom4": 20,
    "custom5": 21,
}

_BIB_TYPE_MAX = max(_BIB_TYPE_NAMES.values())

_BIB_CITE_SERVICE = "com.sun.star.text.textfield.Bibliography"


def canonicalize_bibliography_field_name(name: str) -> str | None:
    """Map a model/IDL alias to the live Fields PropertyValue.Name, or None."""
    raw = (name or "").strip()
    return _BIB_FIELD_FOLDED.get(_bib_name_key(raw)) if raw else None


def resolve_bibliographic_type(value: Any) -> int | None:
    """Coerce a type hint to BibliographyDataType (int). None if unused/invalid."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, int):
        val = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.isascii() and (text.isdigit() or (text.startswith("-") and text[1:].isdigit())):
            val = int(text)
        else:
            return _BIB_TYPE_NAMES.get(text.lower().replace(" ", "").replace("-", ""))
    return val if 0 <= val <= _BIB_TYPE_MAX else None


def collect_bibliography_field_pairs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Build {Name: Value} for Fields. Later keys override earlier ones."""
    pairs: dict[str, Any] = {}
    extra = kwargs.get("fields")
    if isinstance(extra, dict):
        for key, value in extra.items():
            canon = canonicalize_bibliography_field_name(str(key))
            if canon is None or value is None:
                continue
            if canon == "BibiliographicType":
                resolved = resolve_bibliographic_type(value)
                if resolved is not None:
                    pairs[canon] = resolved
            else:
                pairs[canon] = str(value)

    for name in ("Identifier", "Author", "Title", "Year", "Pages"):
        value = kwargs.get(name.lower())
        if value not in (None, ""):
            pairs[name] = str(value)

    type_val = resolve_bibliographic_type(kwargs.get("bibliographic_type"))
    if type_val is not None:
        pairs["BibiliographicType"] = type_val

    if pairs.get("Identifier") in (None, ""):
        text = kwargs.get("text")
        if text not in (None, ""):
            pairs["Identifier"] = str(text)

    return pairs


def fields_sequence_to_dict(raw: Any) -> dict[str, Any]:
    """Map a Fields PropertyValue sequence to {Name: Value} (non-empty only)."""
    result: dict[str, Any] = {}
    try:
        items = list(raw)
    except TypeError:
        return result
    for item in items:
        if not item.Name or item.Value in (None, ""):
            continue
        result[item.Name] = item.Value
    return result


def index_kind_from_uno(idx: Any) -> str:
    """Prefer getServiceName(); fall back to the implementation-name table (_INDEX_IMPL_TO_KIND)."""
    # A missing service name falls through; a closed document must not list as "unknown".
    service = uno_read(lambda: idx.getServiceName() or "", "")
    kind = _INDEX_SERVICE_TO_KIND.get(service)
    if kind:
        return kind

    impl = uno_read(lambda: idx.getImplementationName() or "", "")
    return _INDEX_IMPL_TO_KIND.get(impl) or impl or service or "unknown"


def _index_name(idx: Any, i: int) -> str:
    return uno_read(idx.getName, f"index_{i}")


def is_bibliography_text_field(field: Any) -> bool:
    """True for native Writer bibliography cite fields (not the index table).

    ``SwXTextField::getSupportedServiceNames`` returns both ``...TextField.Bibliography``
    and ``...textfield.Bibliography`` (via ``OldNameToNewName_Impl``).
    """
    return field.supportsService(_BIB_CITE_SERVICE)


def set_bibliography_field_values(field: Any, pairs: dict[str, Any]) -> None:
    """Write Fields as a typed UNO sequence.

    A Python tuple passed to ``setPropertyValue("Fields", …)`` is accepted and
    silently dropped. ``uno.Any("[]com.sun.star.beans.PropertyValue", seq)``
    must go through ``uno.invoke`` (same pattern as CustomShapeGeometry).
    Set this on the descriptor *before* insert so attach() applies aPropSeq.
    """
    seq = tuple(create_property_value(name, value) for name, value in pairs.items())
    typed = uno_any("[]com.sun.star.beans.PropertyValue", seq)
    uno.invoke(field, "setPropertyValue", cast("Any", ("Fields", typed)))


def _pending_changes_warning() -> str:
    """Warning for an index built while the document holds pending insertions or deletions.

    LibreOffice builds entry text with ``ExpandMode::HideDeletions`` whatever the display mode
    (``SwTOXPara::GetText_Impl``, ``sw/source/core/tox/txmsrt.cxx``), so the index reads as if
    every change were accepted and does not follow a later Reject.
    """
    return _(
        "The document holds pending tracked changes, and LibreOffice builds the index as if they "
        "were accepted: struck text is left out (a wholly struck heading leaves a blank row) and "
        "pending insertions are included. Run index_update_all again after the user accepts or rejects them."
    )


class IndexesUpdateAll(ToolWriterIndexBase):
    name: str | None = "index_update_all"
    description: str = (
        "Refresh all document indexes (TOC, alphabetical, bibliography table). "
        "Call after inserting or editing bibliography cites so the reference list updates. "
        "A TOC refresh rebuilds every entry and drops customized direct formatting. "
        "To change one entry without that rebuild, use index_refresh_toc_entry, "
        "index_insert_toc_entry, or index_delete_toc_entry. "
        "Those tools do not call update() and do not recalculate page numbers."
    )
    parameters: dict[str, Any] | None = _EMPTY_PARAMETERS
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        indexes = doc.getDocumentIndexes()
        count = indexes.getCount()
        # sw/source/core/doc/doctxm.cxx:SwTOXBaseSection::Update calls DeleteRedline on
        # the whole index section whether or not Track Changes is recording.
        entries = []
        for i in range(count):
            idx = indexes.getByIndex(i)
            entries.append((idx, _index_name(idx, i)))
        dirty = [
            name for idx, name in entries
            if range_has_redline(doc, idx.getAnchor(), kinds=INSERT_DELETE_REDLINES)
        ]
        if dirty:
            return self._tool_error(
                "Cannot update indexes while %s contain(s) pending tracked insertions or deletions, "
                "because rebuilding the index would discard them. Ask the user to accept or reject "
                "those tracked changes first." % ", ".join(dirty),
                code="INDEX_HAS_TRACKED_CHANGES",
            )
        refreshed = []
        # Each update() adds its own undo actions; one group keeps the rebuild one Ctrl+Z.
        with WriterCompoundUndo(doc, _("WriterAgent: Update indexes")):
            for idx, name in entries:
                idx.update()
                refreshed.append(name)
        result: dict[str, Any] = {"status": "ok", "refreshed": refreshed, "count": count}
        # The indexes themselves hold no Insert/Delete (refused above), so any found are in the indexed text.
        if count > 0 and document_has_tracked_insert_or_delete(doc):
            result["warning"] = _pending_changes_warning()
        if count > 0:
            flag_untracked(
                result,
                doc,
                _("The index rebuild is not recorded as a tracked change (Ctrl+Z undoes it). Tell the user."),
            )
        return result


def _contained(text: Any, outer: Any, inner: Any) -> bool:
    """True when *inner* lies entirely inside *outer*."""
    # Probes degrade; a disposed document must not read as an empty result.
    return uno_read(
        lambda: (
            int(text.compareRegionStarts(outer.getStart(), inner.getStart())) >= 0
            and int(text.compareRegionEnds(inner.getEnd(), outer.getEnd())) != -1
        ),
        False,
    )


def _entry_before(found: Any, content: str) -> tuple[str, str]:
    """The entry paragraph, and that paragraph with this one match replaced.

    ``found.getString()`` is only the matched substring. The entry is the
    paragraph, so the page number and the rest of the line stay in the report.
    """
    try:
        text = found.getText()
        origin = text.createTextCursorByRange(found.getStart())
        origin.gotoStartOfParagraph(False)
        prefix = text.createTextCursorByRange(origin.getStart())
        prefix.gotoRange(found.getStart(), True)
        offset = len(prefix.getString())
        para = text.createTextCursorByRange(origin.getStart())
        para.gotoEndOfParagraph(True)
        entry = para.getString()
        matched = found.getString()
    except Exception:
        return "", ""
    end = offset + len(matched)
    after = entry[:offset] + content + entry[end:]
    return entry[:160], after[:160]


def _resolve_toc_target(
    doc: Any, index: Any
) -> tuple[Any, Any, int | None, dict[str, Any] | None]:
    indexes = doc.getDocumentIndexes()
    count = indexes.getCount()
    if index is None:
        tocs: list[tuple[int, Any]] = []
        for i in range(count):
            item = indexes.getByIndex(i)
            if index_kind_from_uno(item) == "toc":
                tocs.append((i, item))
                if len(tocs) > 1:
                    break
        if len(tocs) != 1:
            return None, None, None, make_tool_error(
                "index is required when the document does not have exactly one table of contents.",
                code="INVALID_PARAM",
            )
        pos, idx = tocs[0]
        return idx, idx.getAnchor(), pos, None

    index_position, index_err = parse_non_negative_int(index, name="index")
    if index_err:
        return None, None, None, make_tool_error(index_err, code="INVALID_PARAM")
    assert index_position is not None
    err = index_error(index_position, count, "document index")
    if err:
        return None, None, None, make_tool_error(err, code="INVALID_PARAM")
    idx = indexes.getByIndex(index_position)
    if index_kind_from_uno(idx) != "toc":
        return None, None, None, make_tool_error(
            "index is not a table of contents.", code="INVALID_PARAM"
        )
    return idx, idx.getAnchor(), index_position, None


def toc_match(
    doc: Any,
    anchor: Any,
    old_content: str,
    occurrence: Any,
    *,
    case_sensitive: bool | None = None,
) -> tuple[Any | None, str | None]:
    """The *occurrence* search hit that lies inside the TOC anchor."""
    text = anchor.getText()
    inside = find_literal_ranges(
        doc,
        old_content,
        case_sensitive=case_sensitive,
        keep=lambda found: _contained(text, anchor, found)
        and _para_style_name(_paragraph_element(found)) != "Contents Heading",
    )[0]
    pick = 0 if occurrence is None else occurrence
    if not inside or pick >= len(inside):
        if occurrence not in (None, 0):
            return None, "occurrence is past the last table-of-contents match."
        return None, "No table-of-contents entry contains that text."
    return inside[pick], None


def _locate_toc_entry(
    doc: Any,
    old_content: str,
    index: Any,
    occurrence: Any,
    *,
    case_sensitive: bool | None = None,
) -> tuple[Any, Any, Any, dict[str, Any] | None]:
    occ, occurrence_error = parse_non_negative_int(occurrence)
    if occurrence_error:
        return None, None, None, make_tool_error(occurrence_error, code="INVALID_PARAM")
    idx, anchor, _pos, err = _resolve_toc_target(doc, index)
    if err is not None:
        return None, None, None, err
    found, find_error = toc_match(
        doc, anchor, old_content.strip(), occ, case_sensitive=case_sensitive
    )
    if find_error:
        return None, None, None, make_tool_error(find_error, code="NOT_FOUND")
    return idx, anchor, found, None


def _commit_toc_mutation(
    doc: Any,
    uno_ctx: Any,
    idx: Any,
    mutate: Callable[[], dict[str, Any] | None],
    preview: dict[str, Any],
    dry_run: bool,
    *,
    failure_message: str,
    failure_code: str = "TOOL_EXECUTION_ERROR",
    deletes: bool = False,
) -> dict[str, Any]:
    """Unprotect one TOC, run *mutate* in one undo context, then protect again.

    A default content index is protected. These one-entry edits must not call
    ``update()`` (that rebuilds every row and drops direct formatting). Clearing
    ``IsProtected`` only for the edit, then restoring it, keeps the flag the
    document had. On failure the undo title is undone so neighbors stay put.
    *mutate* returns an error payload to roll back, or None on success. It runs
    through ``run_in_review_session``, so in Record/Wait and while the user records the
    entry text change is a tracked change and the result says so; *deletes*
    words that result as an entry left in place, struck.
    """
    if dry_run:
        preview["status"] = "ok"
        preview["dry_run"] = True
        return preview

    # A failed read raises before anything is edited and execute_safe reports it.
    was_protected = bool(idx.getPropertyValue("IsProtected"))

    def _wrapped_mutate() -> dict[str, Any] | None:
        if was_protected:
            idx.setPropertyValue("IsProtected", False)
        restore_err: str | None = None
        try:
            res = mutate()
        finally:
            if was_protected:
                try:
                    idx.setPropertyValue("IsProtected", True)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    # Protection restore errors go in restore_err and are raised only
                    # after finally exits, so mutate() exceptions propagate and Python
                    # 3.14+ does not warn on return inside finally.
                    restore_err = "Could not restore table-of-contents protection."
        if restore_err is not None:
            raise ToolExecutionError(restore_err)
        return res

    undo_title = next_agent_edit_undo_title()
    error, recorded = commit_recorded_mutation(
        doc,
        uno_ctx,
        undo_title,
        _wrapped_mutate,
        "this table of contents entry edit",
        failure_message,
        code=failure_code,
    )
    if error is not None:
        return error
    preview["status"] = "ok"
    preview["dry_run"] = False
    if recorded and deletes:
        flag_tracked_delete(preview, "The entry is")
    elif recorded:
        flag_tracked(preview)
    return preview


def _one_line(text: str, repl: str) -> str:
    return text.replace("\n", repl).replace("\r", repl)


# Generated TOC rows use paragraph styles "Contents 1" … "Contents 10"
# (the title is "Contents Heading"). Probed on LibreOffice: the page number
# is plain digits in the same text portion as the title ("Alpha title\\t1"),
# not a page field. The outline or bookmark URL covers that whole portion.
_CONTENTS_LEVEL_PREFIX = "Contents "


def _outline_level(style: str) -> int | None:
    """1-10 from a ``Contents N`` paragraph style, else None."""
    if not style.startswith(_CONTENTS_LEVEL_PREFIX):
        return None
    tail = style[len(_CONTENTS_LEVEL_PREFIX):]
    if not tail.isdigit():
        return None
    level = int(tail)
    return level if 1 <= level <= 10 else None


def _para_style_name(para: Any) -> str:
    # Unknown on some objects inside the anchor; a disposed paragraph is not an empty style.
    return uno_read(lambda: str(para.getPropertyValue("ParaStyleName") or ""), "")


def _paragraph_style_exists(doc: Any, name: str) -> bool:
    # A missing style family is "not found"; disposal is not.
    return uno_read(lambda: bool(doc.getStyleFamilies().getByName("ParagraphStyles").hasByName(name)), False)


def _paragraphs_in_anchor(anchor: Any) -> list[Any]:
    """Paragraphs of the document text that lie inside the TOC anchor."""
    text = anchor.getText()
    enum = text.createEnumeration()
    # Elements are in document order, so nothing after the anchor end can be contained.
    # compareRegionStarts(a, b) is 1 when a starts before b and -1 when after.
    end = anchor.getEnd()
    rows: list[Any] = []
    for para in iter_elements(enum):
        if _contained(text, anchor, para):
            rows.append(para)
        elif uno_read(lambda: int(text.compareRegionStarts(para.getStart(), end)) < 0, False):
            break
    return rows


def _paragraph_element(found: Any) -> Any | None:
    """The paragraph object that contains the search hit *found*.

    The hit's own createEnumeration yields the paragraphs it overlaps.
    A hit that spans two paragraphs matches none.
    """
    enum = found.createEnumeration()
    text = found.getText()
    for para in iter_elements(enum):
        if _contained(text, para, found):
            return para
    return None


def _paragraph_hyperlink(para: Any) -> str:
    """Internal hyperlink on this TOC row.

    Generated entries store ``HyperLinkURL`` on the text portions (often
    ``#…|outline`` or a ``#__RefHeading___Toc…`` bookmark), not as a separate
    field. An outline URL wins over another fragment; a fragment wins over an
    external URL. This read does not export the paragraph.
    """
    outline = ""
    internal = ""
    other = ""
    portions = uno_read(lambda: para.createEnumeration(), None)
    for portion, _kind in iter_portions(portions):
        if portion is None:
            continue
        # Some portion types have no HyperLinkURL. Disposal is not that case.
        url = uno_read(lambda: portion.getPropertyValue("HyperLinkURL") or "", "")
        if not url:
            continue
        if "|outline" in url:
            outline = url
            break
        if url.startswith("#") and not internal:
            internal = url
        elif not other:
            other = url
    found_url = outline or internal or other
    if found_url:
        return found_url
    return uno_read(lambda: para.getPropertyValue("HyperLinkURL") or "", "")


def toc_entry_rows(doc: Any, anchor: Any, *, include_links: bool = False) -> list[dict[str, Any]]:
    """Visible text and outline level (plus hyperlink when requested) for each TOC row.

    Walks paragraphs inside the index anchor, the same read insert and delete
    already use. Does not call ``ContentIndex.update()`` and does not export
    the document. The ``Contents Heading`` title is not a row, and neither is an
    entry that a pending tracked deletion strikes whole: the edit tools cannot
    find it, and Accept removes it.

    Links are omitted by default so models do not echo or corrupt them; the
    host rewrites outline URLs on rename and preserves existing hyperlinks.
    """
    rows: list[dict[str, Any]] = []
    deletions = TrackedDeletions(doc)
    for para in _paragraphs_in_anchor(anchor):
        style = _para_style_name(para)
        if style == "Contents Heading":
            continue
        text = deletions.text_of(para)
        if not text.strip():
            continue
        row: dict[str, Any] = {
            "text": text,
            "level": _outline_level(style),
        }
        if include_links:
            row["hyperlink_url"] = _paragraph_hyperlink(para)
        rows.append(row)
    return rows


def _compose_toc_line(content: str, page: str | None, sibling_text: str) -> tuple[str, str, bool]:
    """One TOC line, the page text used, and whether that page came from the sibling.

    *content* may already be ``Title\\tpage``. Otherwise the sibling's tab and
    page digits are appended when the sibling has them. Omit *page* to copy
    those digits; pass *page* to write that text instead.
    """
    if "\t" in content:
        explicit = content.rsplit("\t", 1)[1]
        return content, explicit, False
    sibling_page = None
    if "\t" in sibling_text:
        sibling_page = sibling_text.rsplit("\t", 1)[1]
    if page is None:
        if sibling_page is None:
            return content, "", False
        return content + "\t" + sibling_page, sibling_page, True
    return content + "\t" + page, page, False


_CLONED_CHAR_PROPS = (
    "CharColor",
    "CharUnderline",
    "CharWeight",
    "CharPosture",
    "CharFontName",
    "CharHeight",
    "CharStyleName",
    "CharBackColor",
)


def _char_props(para: Any, with_link: bool) -> dict[str, Any]:
    """Direct character properties and link character styles of the sibling row's first text portion.

    Copies only direct formatting overrides from the sibling portion; inherited style
    values are not copied as direct attributes. When *with_link* is true, the sibling's
    link character styles (UnvisitedCharStyleName / VisitedCharStyleName) are copied so
    the new link inherits appearance identically without painting default Internet Link styles.
    When *with_link* is false, link style properties are dropped so an unlinked row does not
    create an empty hyperlink. When an inserted row specifies a different outline level,
    setting that level's Contents N paragraph style resets paragraph-level direct formatting
    so the new row takes that level's style look.
    """
    props: dict[str, Any] = {}
    portions: Any = uno_read(lambda: para.createEnumeration(), None)
    for portion, kind in iter_portions(portions):
        if portion is None:
            continue
        # A non-Text portion and an unreadable one both read as "" and are skipped.
        chunk = uno_read(lambda: portion.getString() if kind == "Text" else "", "")
        if not chunk:
            continue
        props = read_link_look(portion, _CLONED_CHAR_PROPS)
        if not with_link:
            for key in LINK_STYLE_PROPS:
                props.pop(key, None)
        break
    return props


def _snapshot_tab_stops(para: Any) -> tuple[Any, ...]:
    """Copy of *para*'s tab stops as fresh TabStop structs.

    The live sequence cannot be written back: a Python tuple of those structs
    is refused with IllegalArgumentException, and the objects themselves do not
    round-trip through ``uno.Any``. ``styles._set_style_property`` builds new
    structs and passes ``[]com.sun.star.style.TabStop`` via ``uno.invoke``.
    """
    tabs: list[Any] = uno_read(lambda: list(para.getPropertyValue("ParaTabStops") or ()), [])
    if not tabs:
        return ()

    built = []
    for src in tabs:
        stop = cast("Any", uno.createUnoStruct("com.sun.star.style.TabStop"))
        stop.Position = src.Position
        stop.Alignment = src.Alignment
        stop.FillChar = src.FillChar
        stop.DecimalChar = src.DecimalChar
        built.append(stop)
    return tuple(built)


def _apply_tab_stops(cursor: Any, stops: tuple[Any, ...]) -> None:
    uno.invoke(cursor, "setPropertyValue", cast("Any", ("ParaTabStops", uno_any("[]com.sun.star.style.TabStop", stops))))


def _select_paragraph(cursor: Any) -> Any:
    text = cursor.getText()
    para = text.createTextCursorByRange(cursor.getStart())
    para.gotoStartOfParagraph(False)
    para.gotoEndOfParagraph(True)
    return para


def _insert_toc_paragraph(
    text: Any,
    ref_para: Any,
    position: str,
    new_text: str,
    style_name: str,
    tab_stops: tuple[Any, ...] | None,
    url: str | None,
    char_props: dict[str, Any],
) -> str:
    """Insert one paragraph before or after *ref_para*. Return its text.

    Inserting a break at the start of *ref_para* leaves the cursor in the
    original row. ``gotoPreviousParagraph`` steps into the new empty paragraph
    so the neighbor's text is not prefixed. A break at the end already leaves
    the cursor in the new paragraph (probed on LibreOffice).
    """
    if position == "before":
        cursor = text.createTextCursorByRange(ref_para.getStart())
        cursor.gotoStartOfParagraph(False)
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        if cursor.gotoPreviousParagraph(False) is not True:
            raise RuntimeError("could not reach the inserted TOC paragraph")
    else:
        cursor = text.createTextCursorByRange(ref_para.getEnd())
        cursor.gotoEndOfParagraph(False)
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, new_text, False)
    para = _select_paragraph(cursor)
    para.setPropertyValue("ParaStyleName", style_name)
    # After the style, so a direct tab override is not reset by Contents N.
    if tab_stops:
        _apply_tab_stops(para, tab_stops)
    # Style and tab writes can drop the selection. Re-select, then set the URL
    # and the sibling's Char* on that same cursor. A later cursor does not
    # undo the Internet-link colour and underline that HyperLinkURL paints.
    para = _select_paragraph(para)
    if url:
        para.setPropertyValue("HyperLinkURL", url)
    write_link_look(para, char_props)
    return para.getString()


def _remove_paragraph(text: Any, para: Any, anchor: Any) -> None:
    """Delete *para* including its paragraph break, leaving the next row intact.

    Select from this paragraph start to the next paragraph start so the range
    is the row plus the break, not the next row's first character
    (``goRight(1)`` after ``gotoEndOfParagraph`` is version-fragile; same
    approach as ``notebook_runner._delete_paragraph_at``). The last paragraph
    of the text has no next row, so the preceding break is removed instead of
    leaving an empty paragraph behind.
    """
    sel = text.createTextCursorByRange(para.getStart())
    sel.gotoStartOfParagraph(False)
    nxt = text.createTextCursorByRange(sel.getStart())
    if nxt.gotoNextParagraph(False) is True:
        if _contained(text, anchor, nxt):
            nxt.gotoStartOfParagraph(False)
            sel.gotoRange(nxt.getStart(), True)
            sel.setString("")
            return
    prev = text.createTextCursorByRange(sel.getStart())
    if prev.gotoPreviousParagraph(False) is True:
        prev.gotoEndOfParagraph(False)
        end = text.createTextCursorByRange(sel.getStart())
        end.gotoEndOfParagraph(False)
        prev.gotoRange(end.getEnd(), True)
        prev.setString("")
        return
    sel.gotoEndOfParagraph(True)
    sel.setString("")


class IndexesRefreshTocEntry(ToolWriterIndexBase):
    name: str | None = "index_refresh_toc_entry"
    description: str = (
        "Replace one substring inside a single table-of-contents entry and, when that "
        "text sits in one outline hyperlink (#…|outline), update that URL. "
        "Does not call index update(), so other entries, tabs, page numbers, and direct "
        "formatting stay. Page numbers are left as they are. "
        "index_update_all is the full rebuild and drops customized TOC formatting. "
        "Pass hyperlink_url to set the outline target, including when content equals "
        "old_content. Bookmark targets are not rewritten. "
        "To add or remove one row, use index_insert_toc_entry or index_delete_toc_entry."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "old_content": {"type": "string", "description": "Substring to find inside the TOC entry."},
            "content": {"type": "string", "description": "Plain text to write in its place. May equal old_content when only hyperlink_url should change."},
            "hyperlink_url": {"type": "string", "description": "Exact outline URL (#…|outline) when the match overlaps exactly one outline link. Omit to substitute old_content once outside the |outline suffix."},
            "index": {"type": "integer", "minimum": 0, "description": "Document index position from index_list. Omit when the document has exactly one TOC."},
            "occurrence": {"type": "integer", "minimum": 0, "description": "0-based match inside the TOC only. Omit for the first. Body text with the same words is not a match."},
            "dry_run": {"type": "boolean", "description": "Do not edit. Report text (the entry before) and text_after, plus the outline URL before and after when the match is one |outline link."},
            "case_sensitive": {"type": "boolean", "description": f"For old_content: {LADDER_CASE_SENSITIVE_DESCRIPTION}"},
        },
        "required": ["old_content", "content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        old_content: str = kwargs["old_content"]
        content: str = kwargs["content"]
        if not old_content.strip():
            return self._tool_error("old_content must be a non-empty string.", code="INVALID_PARAM")
        content = _one_line(content, " ")
        if content_has_markup(content):
            return self._tool_error(
                "index_refresh_toc_entry takes plain text so the entry's formatting stays.",
                code="INVALID_PARAM")
        raw_url = kwargs.get("hyperlink_url")
        override = None
        if raw_url is not None:
            if not raw_url.strip():
                return self._tool_error("hyperlink_url must be a non-empty string.", code="INVALID_PARAM")
            override = _one_line(raw_url, "")
        idx, _anchor, found, err = _locate_toc_entry(
            doc,
            old_content,
            kwargs.get("index"),
            kwargs.get("occurrence"),
            case_sensitive=kwargs.get("case_sensitive"),
        )
        if err is not None:
            return err
        refused, _own = replace_refusal(doc, found, recorded=edit_is_recorded(doc))
        if refused is not None:
            return refused
        preview = self._preview(found, content, override)
        if preview.get("status") == "error":
            return preview
        return self._write(
            ctx, doc, idx, found, content, override, preview, bool(kwargs.get("dry_run"))
        )

    def _override_error(self, override: Any, snapshot: Any) -> dict[str, Any] | None:
        if override and len(snapshot.links) != 1:
            return self._tool_error(
                "hyperlink_url applies only when the match overlaps exactly one outline hyperlink (|outline).",
                code="INVALID_PARAM")
        return None

    def _preview(self, found: Any, content: str, override: Any) -> dict[str, Any]:
        snapshot = capture_outline_hyperlinks(found)
        err = self._override_error(override, snapshot)
        if err is not None:
            return err
        plans = plan_outline_updates(snapshot.links, snapshot.matched, content, override)
        reports = public_hyperlink_reports(plans)
        before, after = _entry_before(found, content)
        preview: dict[str, Any] = {"text": before, "text_after": after}
        preview.update(hyperlink_fields(reports))
        return preview

    def _write(
        self,
        ctx: Any,
        doc: Any,
        idx: Any,
        found: Any,
        content: str,
        override: Any,
        preview: Any,
        dry_run: bool,
    ) -> dict[str, Any]:
        def mutate() -> dict[str, Any] | None:
            snapshot = capture_outline_hyperlinks(found)
            err = self._override_error(override, snapshot)
            if err is not None:
                return err
            point = collapsed_anchor(found)
            replace_preserving_format(
                doc, found, content, in_undo_context=True, split_author=False)
            try:
                lived = (TrackedDeletions(doc).text_of(_select_paragraph(point)) or "")[:160]
            except Exception as exc:
                reraise_if_disposed(exc)
                lived = ""
            if lived:
                preview["text_after"] = lived
            if snapshot.links or snapshot.preserve_url:
                reports = restore_links(doc, point, snapshot, content, override)
                preview.update(hyperlink_fields(reports))
            return None

        return _commit_toc_mutation(
            doc,
            ctx.ctx,
            idx,
            mutate,
            preview,
            dry_run,
            failure_message="TOC entry update failed; the change was rolled back",
            failure_code="HYPERLINK_UPDATE_FAILED",
        )


class IndexesDeleteTocEntry(ToolWriterIndexBase):
    name: str | None = "index_delete_toc_entry"
    description: str = (
        "Delete one table-of-contents entry (the whole paragraph). "
        "Identify it the same way as index_refresh_toc_entry: old_content matched "
        "inside the TOC only, plus optional index and occurrence. "
        "Does not call index update(), so neighboring entries, tabs, and direct formatting stay. "
        "index_update_all is the full rebuild and drops customized TOC formatting. "
        "The agent decides which row is obsolete; this tool does not compare the outline."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "old_content": {"type": "string", "description": "Plain text to find inside the TOC entry to delete."},
            "index": {"type": "integer", "minimum": 0, "description": "Document index position from index_list. Omit when the document has exactly one TOC."},
            "occurrence": {"type": "integer", "minimum": 0, "description": "0-based match inside the TOC only. Omit for the first. Body text with the same words is not a match."},
            "dry_run": {"type": "boolean", "description": "Do not edit. Report text (the entry that would be removed) and an empty text_after."},
            "case_sensitive": {"type": "boolean", "description": f"For old_content: {LADDER_CASE_SENSITIVE_DESCRIPTION}"},
        },
        "required": ["old_content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        old_content: str = kwargs["old_content"]
        if not old_content.strip():
            return self._tool_error("old_content must be a non-empty string.", code="INVALID_PARAM")
        if content_has_markup(old_content):
            return self._tool_error(
                "index_delete_toc_entry takes plain text so the entry match stays a substring.",
                code="INVALID_PARAM")
        idx, anchor, found, err = _locate_toc_entry(
            doc,
            old_content,
            kwargs.get("index"),
            kwargs.get("occurrence"),
            case_sensitive=kwargs.get("case_sensitive"),
        )
        if err is not None:
            return err
        para = _paragraph_element(found)
        if para is None:
            return self._tool_error("Could not read the TOC entry.", code="TOOL_EXECUTION_ERROR")
        entry = para.getString()[:160]
        preview: dict[str, Any] = {"text": entry, "text_after": ""}

        def mutate() -> dict[str, Any] | None:
            _remove_paragraph(anchor.getText(), para, anchor)
            return None

        return _commit_toc_mutation(
            doc,
            ctx.ctx,
            idx,
            mutate,
            preview,
            bool(kwargs.get("dry_run")),
            failure_message="TOC entry delete failed; the change was rolled back",
            deletes=True,
        )


def _page_text(raw: str | None) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if not raw.strip():
        return None, "page must be plain text."
    page = _one_line(raw.strip(), " ")
    if content_has_markup(page):
        return None, "page must be plain text."
    return page, None


def _outline_url(raw: str | None) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if not raw.strip():
        return None, "hyperlink_url must be a non-empty string."
    url = raw.strip()
    # Discussion #1426: a TOC row may jump to a text table. LibreOffice stores
    # that as #Name|table. The table:Name locator is a different address, and
    # this string is not an outline title, so it is stored as given.
    if not url.startswith("#") or ("|outline" not in url and "|table" not in url):
        return None, (
            "hyperlink_url must be an outline target (#…|outline) "
            "or a text-table target (#Name|table)."
        )
    return _one_line(url, ""), None


class IndexesInsertTocEntry(ToolWriterIndexBase):
    name: str | None = "index_insert_toc_entry"
    description: str = (
        "Insert one new row into an existing table of contents. "
        "Does not call index update(), and does not modify neighboring entries. "
        "Clones the sibling row's Contents N paragraph style, direct character formatting, "
        "and tab stops. Set hyperlink_url to an outline target (#…|outline) or a text-table "
        "target (#Name|table). "
        "Page numbers follow the sibling row: plain text after a tab (generated TOC rows "
        "store digits in the entry, not a page field). Pass page to set that text when the "
        "new row is not on the sibling's page; omit it to copy the sibling's page text. "
        "position is before, after (both need old_content), or end (after the last TOC entry). "
        "index_update_all is the full rebuild and drops customized TOC formatting. "
        "The agent decides what is missing; this tool does not sync the outline."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "Plain text of the new entry title. May be the full line (Title followed by a tab and the page) when page is omitted."},
            "page": {"type": "string", "description": "Plain page text written after a tab. Omit to copy the sibling row's page text. Not a page-number field."},
            "hyperlink_url": {"type": "string", "description": "Outline target (#…|outline) or text-table target (#Name|table) for the new row only. Omit to leave the new row unlinked."},
            "position": enum_param(
                ["before", "after", "end"],
                "Where to insert the one row. before/after need old_content. end appends after the last TOC entry.",
                default="end",
            ),
            "old_content": {"type": "string", "description": "Plain text of the existing TOC entry to insert before or after. Not used when position is end."},
            "level": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Contents N paragraph style (1-10). Omit to clone the sibling entry's style."},
            "index": {"type": "integer", "minimum": 0, "description": "Document index position from index_list. Omit when the document has exactly one TOC."},
            "occurrence": {"type": "integer", "minimum": 0, "description": "0-based match inside the TOC only, when position is before or after. Omit for the first."},
            "dry_run": {"type": "boolean", "description": "Do not edit. Report text (the sibling entry) and text_after (the row that would be inserted)."},
            "case_sensitive": {"type": "boolean", "description": f"For old_content: {LADDER_CASE_SENSITIVE_DESCRIPTION}"},
        },
        "required": ["content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        content: str = kwargs["content"]
        if not content.strip():
            return self._tool_error("content must be a non-empty string.", code="INVALID_PARAM")
        content = _one_line(content.strip(), " ")
        if content_has_markup(content):
            return self._tool_error(
                "index_insert_toc_entry takes plain text so the new entry's formatting can be cloned.",
                code="INVALID_PARAM")
        page, page_error = _page_text(kwargs.get("page"))
        if page_error:
            return self._tool_error(page_error, code="INVALID_PARAM")
        if page is not None and "\t" in content:
            return self._tool_error(
                "Pass either a full line in content (title, tab, page) or a separate page, not both.",
                code="INVALID_PARAM")
        url, url_error = _outline_url(kwargs.get("hyperlink_url"))
        if url_error:
            return self._tool_error(url_error, code="INVALID_PARAM")
        position = kwargs["position"]
        old_content: str | None = kwargs.get("old_content")
        occurrence, occurrence_error = parse_non_negative_int(kwargs.get("occurrence"))
        if position == "end":
            if old_content not in (None, ""):
                return self._tool_error(
                    "old_content is only used when position is before or after.",
                    code="INVALID_PARAM")
            if occurrence is not None:
                return self._tool_error(
                    "occurrence is only used when position is before or after.",
                    code="INVALID_PARAM")
            needle = ""
        else:
            if not old_content or not old_content.strip():
                return self._tool_error(
                    "old_content is required when position is before or after.",
                    code="INVALID_PARAM")
            if content_has_markup(old_content):
                return self._tool_error(
                    "old_content must be plain text.",
                    code="INVALID_PARAM")
            needle = old_content.strip()
        if occurrence_error:
            return self._tool_error(occurrence_error, code="INVALID_PARAM")
        level = kwargs.get("level")
        if level is not None and not 1 <= level <= 10:
            return self._tool_error("level must be an integer from 1 to 10.", code="INVALID_PARAM")
        idx, anchor, _pos, err = _resolve_toc_target(doc, kwargs.get("index"))
        if err is not None:
            return err
        paragraphs = _paragraphs_in_anchor(anchor)
        if position == "end":
            entries = [
                para for para in paragraphs
                if _outline_level(_para_style_name(para)) is not None
            ]
            ref = entries[-1] if entries else (paragraphs[-1] if paragraphs else None)
        else:
            found, find_error = toc_match(
                doc,
                anchor,
                needle,
                occurrence,
                case_sensitive=kwargs.get("case_sensitive"),
            )
            if find_error:
                return self._tool_error(find_error, code="NOT_FOUND")
            ref = _paragraph_element(found)
        if ref is None:
            return self._tool_error(
                "The table of contents has no paragraph to insert beside.",
                code="TOOL_EXECUTION_ERROR")
        style_name, style_error = self._style_name(doc, ref, level)
        if style_error:
            return self._tool_error(style_error, code="INVALID_PARAM")
        assert style_name is not None
        sibling_text = ref.getString()
        line, page_used, page_from_sibling = _compose_toc_line(content, page, sibling_text)
        ref_is_contents = _outline_level(_para_style_name(ref)) is not None
        copy_tabs = level is None and ref_is_contents
        # Snapshot before the edit. The sibling paragraph object is not stable
        # once a row is inserted beside it.
        tab_stops = _snapshot_tab_stops(ref) if copy_tabs else None
        char_props = _char_props(ref, bool(url)) if ref_is_contents else {}
        preview: dict[str, Any] = {
            "text": sibling_text[:160],
            "text_after": line[:160],
            "position": position,
            "para_style": style_name,
            "page": page_used,
            "page_from_sibling": page_from_sibling,
        }
        if url:
            preview["hyperlink_url"] = url

        def mutate() -> dict[str, Any] | None:
            lived = _insert_toc_paragraph(
                anchor.getText(), ref, position, line, style_name, tab_stops, url, char_props)
            if lived:
                preview["text_after"] = lived[:160]
            return None

        return _commit_toc_mutation(
            doc,
            ctx.ctx,
            idx,
            mutate,
            preview,
            bool(kwargs.get("dry_run")),
            failure_message="TOC entry insert failed; the change was rolled back",
        )

    def _style_name(self, doc: Any, ref: Any, level: int | None) -> tuple[str | None, str | None]:
        if level is not None:
            name = "Contents %d" % level
            if not _paragraph_style_exists(doc, name):
                return None, "Paragraph style %s was not found." % name
            return name, None
        style = _para_style_name(ref)
        if _outline_level(style) is not None:
            return style, None
        if _paragraph_style_exists(doc, "Contents 1"):
            return "Contents 1", None
        if style:
            return style, None
        return None, "Could not choose a TOC paragraph style."


class IndexesList(ToolWriterIndexBase):
    name: str | None = "index_list"
    description: str = (
        "List document indexes (TOC, alphabetical, user, bibliography tables). "
        "type matches index_create kind (bibliography via getServiceName). "
        "For in-flow cites use index_list_cites, not this tool. "
        "For TOC row text and outline level use index_list_toc_entries."
    )
    parameters: dict[str, Any] | None = _EMPTY_PARAMETERS
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        indexes = doc.getDocumentIndexes()
        count = indexes.getCount()
        result = []
        for i in range(count):
            idx = indexes.getByIndex(i)
            name = _index_name(idx, i)
            title = uno_read(lambda: idx.Title, "")
            result.append({
                "index": i,
                "name": name,
                "title": title,
                "type": index_kind_from_uno(idx),
            })
        return {"status": "ok", "indexes": result, "count": count}


class IndexesListTocEntries(ToolWriterIndexBase):
    name: str | None = "index_list_toc_entries"
    description: str = (
        "List table-of-contents rows by reading the index paragraphs. "
        "Each row is the visible text and the outline level (Contents 1-10). "
        "Pass include_links=true to include the internal HyperLinkURL (including #…|outline); "
        "renames keep links without hyperlink_url. "
        "Does not export the document and does not call index update(). "
        "Use this to inspect or validate TOC entries. "
        "index_list returns only the index name and type. "
        "Do not use get_content for a linked TOC: that export runs "
        "the XHTML Writer filter, entry text often comes back empty, and a long outline can hang."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "index": {"type": "integer", "minimum": 0, "description": "Document index position from index_list. Omit when the document has exactly one TOC."},
            "include_links": {"type": "boolean", "description": "Include internal hyperlink URLs on each row. Outline links are preserved automatically during renames.", "default": False},
        },
        "required": [],
    }
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        # Listing TOC rows must not call get_content. That
        # exports the whole document through the XHTML Writer filter on
        # the LibXSLT thread. A linked TOC comes back with empty entry
        # text, and a long outline can sit there for minutes, while the
        # UI stays on "Running delegate (indexes)". The one-row update,
        # insert, and delete tools already read these paragraphs and do
        # not hang. This listing uses that same read: text, level, and
        # optional hyperlink, without a full-document export and without
        # ContentIndex.update() (update rebuilds every row and drops
        # customized formatting).
        doc = ctx.doc
        index = kwargs.get("index")
        include_links = kwargs["include_links"]
        _unused_idx, anchor, position, err = _resolve_toc_target(doc, index)
        if err is not None:
            return err
        entries = toc_entry_rows(doc, anchor, include_links=include_links)
        return {
            "status": "ok",
            "index": position,
            "count": len(entries),
            "entries": entries,
        }


class IndexesListCites(ToolWriterIndexBase):
    name: str | None = "index_list_cites"
    description: str = (
        "List native bibliography cite fields (TextField.Bibliography). "
        "Returns identifier, key Fields (Author, Title, Year, Pages, type), and location. "
        "Does not list the bibliography table — use index_list for that."
    )
    parameters: dict[str, Any] | None = _EMPTY_PARAMETERS
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc

        fields = doc.getTextFields()
        enum = fields.createEnumeration()
        cites: list[Any] = []
        labeler = LocationLabeler(doc)
        scanned = 0
        for field in iter_elements(enum):
            scanned += 1
            if not is_bibliography_text_field(field):
                continue
            # Probes degrade; a disposed document must not read as an empty result.
            empty: dict[str, Any] = {}
            mapped = uno_read(lambda: fields_sequence_to_dict(field.getPropertyValue("Fields")), empty)
            location = uno_read(lambda: labeler.describe(field.getAnchor()), "unknown")
            presentation = uno_read(lambda: field.getPresentation(False), "")
            cites.append({
                "id": len(cites) + 1,
                "identifier": str(mapped.get("Identifier") or ""),
                "author": mapped.get("Author", ""),
                "title": mapped.get("Title", ""),
                "year": mapped.get("Year", ""),
                "pages": mapped.get("Pages", ""),
                "bibliographic_type": mapped.get("BibiliographicType"),
                "fields": mapped,
                "location": location,
                "presentation": presentation,
            })
        return {"status": "ok", "cites": cites, "count": len(cites), "fields_scanned": scanned}


class IndexesCreate(ToolWriterIndexBase):
    name: str | None = "index_create"
    description: str = (
        "Create a document index (toc, alphabetical, user, illustration, table, object, bibliography). "
        "kind=bibliography inserts the reference table (com.sun.star.text.Bibliography); "
        "cites must already exist or be added with index_add_mark kind=bibliography, then index_update_all. "
        "Use target='beginning', 'end', or 'selection'. "
        "Use target='search' with old_content to find and replace text."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "kind": enum_param(
                ["toc", "alphabetical", "user", "illustration", "table", "object", "bibliography"],
                "The type of index to create.",
            ),
            "title": {"type": "string", "description": "The title for the index (e.g., 'Table of Contents')."},
            "create_from_outline": {"type": "boolean", "default": True, "description": "Whether to create the index from the document outline (mainly for toc)."},
            **target_params("the index"),
        },
        "required": ["kind"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        index_kind = kwargs["kind"]
        title = kwargs.get("title")
        create_from_outline = kwargs["create_from_outline"]

        # schema enum rejects an unknown kind before execute.
        service_name = _INDEX_KIND_TO_SERVICE[index_kind]

        index = doc.createInstance(service_name)
        if title is not None:
            index.Title = title

        # An illustration, table or object index collects nothing until its source is set.
        category = ""
        if index_kind == "toc":
            index.CreateFromOutline = create_from_outline
        elif index_kind in ("illustration", "table"):
            category = "Table" if index_kind == "table" else _illustration_category(doc)
            index.LabelCategory = category
        elif index_kind == "object":
            for prop in _OBJECT_INDEX_SOURCES:
                index.setPropertyValue(prop, True)

        replaced_pending = False
        # Read before the insert, so only changes in the text the index is built from count.
        pending_changes = document_has_tracked_insert_or_delete(doc)

        def mutate(cursor: Any) -> dict[str, Any] | None:
            nonlocal replaced_pending
            if tracked_change_before_point(doc, cursor.getStart()):
                return self._tool_error(
                    "The index would split a pending tracked change, and accepting or rejecting it "
                    "would then delete other text. Do not accept or reject that change; insert "
                    "the index elsewhere (for example target='beginning'), or ask the user to resolve it first.",
                    code="INDEX_IN_TRACKED_CHANGE",
                )
            strike = kwargs.get("target", "selection") == "search"
            # index_create passes replace_match=False and strikes the match itself. This refuses even
            # while recording, because inserting the index and then striking the match while recording
            # moves one more character into the other author's deletion (test_indexes_refuse_crossing_deletion_uno).
            if strike and TrackedDeletions(doc).overlaps(cursor):
                return self._tool_error(CROSSES_DELETION_MESSAGE, code="MATCH_CROSSES_DELETION")
            # Insert first while recording so the Delete redline does not stretch over the index;
            # delete first otherwise so a match at paragraph end leaves no extra empty paragraph.
            if is_recording_changes(doc):
                cursor.getText().insertTextContent(cursor, index, False)
                if strike:
                    cursor.setString("")
                # Deleting our own pending insertion removes it, so the cursor collapses.
                replaced_pending = strike and not cursor.isCollapsed()
            else:
                if strike:
                    cursor.setString("")
                cursor.getText().insertTextContent(cursor, index, False)
            index.update()
            return None

        error, _recorded = insert_at_target(ctx, kwargs, mutate, what="the index", replace_match=False, block=True)
        if error is not None:
            return error

        empty = _index_has_no_entries(index)
        if empty:
            if index_kind == "toc" and not create_from_outline:
                how_to_fill = (
                    "This index ignores headings, so index_update_all will not fill it; "
                    "it must be created with create_from_outline=true to collect them."
                )
            else:
                source = _EMPTY_INDEX_HINTS[index_kind].format(category=category)
                how_to_fill = f"Add {source} and run index_update_all to populate it."
            message = f"Created '{index_kind}' index, but it is currently empty (only the title was inserted). {how_to_fill}"
        else:
            message = f"Created '{index_kind}' index successfully"

        res: dict[str, Any] = {
            "status": "ok",
            "message": message,
            "title": title,
        }
        if empty:
            res["empty"] = True
        if replaced_pending:
            warning = _(
                "The index itself is not a tracked change: rejecting changes does not remove it. "
                "The text it replaced is a tracked deletion pending the user's review, so that text "
                "is still in the document until the user accepts it."
            )
        else:
            warning = _("The index itself is not a tracked change: rejecting changes does not remove it.")
        if pending_changes:
            res["warning"] = _pending_changes_warning()
        flag_untracked(res, doc, warning, replaced_pending=replaced_pending)
        return res


class IndexesAddMark(ToolWriterIndexBase):
    name: str | None = "index_add_mark"
    description: str = (
        "Insert an index mark or a bibliography cite at target. "
        "With target='search' the mark or cite is placed at the start of the match and the matched text is kept, not replaced. "
        "kind=alphabetical|user creates DocumentIndexMark / UserIndexMark (primary_key/secondary_key). "
        "kind=bibliography creates TextField.Bibliography — not an index mark; "
        "set Identifier/Author/Title/Year/Pages (text defaults to Identifier). "
        "primary_key is ignored for cites. After cite changes call index_update_all "
        "so the bibliography table refreshes. Do not use field_insert for product cites."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Index mark entry, or Identifier fallback for kind=bibliography."},
            "kind": enum_param(
                ["alphabetical", "user", "bibliography"],
                "alphabetical/user = index mark; bibliography = TextField.Bibliography cite.",
            ),
            "primary_key": {"type": "string", "description": "Alphabetical index primary key. Ignored for bibliography."},
            "secondary_key": {"type": "string", "description": "Alphabetical index secondary key. Ignored for bibliography."},
            "identifier": {"type": "string", "description": "Cite key (Fields.Identifier). Defaults from text when omitted."},
            "author": {"type": "string", "description": "Cite author. Ignored unless kind=bibliography."},
            "title": {"type": "string", "description": "Cite title. Ignored unless kind=bibliography."},
            "year": {"description": "Cite year (string or integer). Ignored unless kind=bibliography."},
            "pages": {"type": "string", "description": "Cite pages / locator. Ignored unless kind=bibliography."},
            "bibliographic_type": {
                "description": "BibliographyDataType name or int (book, article, …). Ignored unless kind=bibliography.",
            },
            "fields": {
                "type": "object",
                "description": "Extra/override Fields names (Identifier, Author, ISBN, …). Ignored unless kind=bibliography.",
            },
            **target_params(
                "the mark or cite",
                old_content_description=(
                    "Text to find if target = 'search'; the mark or cite goes at the start of the match and the text is kept."
                ),
            ),
        },
        "required": ["text"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        mark_text = kwargs["text"]
        index_kind = kwargs.get("kind", "alphabetical")
        primary_key = kwargs.get("primary_key")
        secondary_key = kwargs.get("secondary_key")

        if index_kind == "bibliography":
            return self._insert_bibliography_cite(ctx, kwargs)

        service_name = "com.sun.star.text.DocumentIndexMark"
        if index_kind == "user":
            service_name = "com.sun.star.text.UserIndexMark"

        mark = doc.createInstance(service_name)
        mark.setPropertyValue("AlternativeText", mark_text)

        if index_kind == "alphabetical":
            mark.setPropertyValue("PrimaryKey", primary_key or "")
            mark.setPropertyValue("SecondaryKey", secondary_key or "")

        return self._insert_kept(
            ctx,
            kwargs,
            mark,
            "the index mark",
            {"status": "ok", "message": f"Added '{index_kind}' index mark for '{mark_text}'"},
        )

    def _insert_kept(
        self,
        ctx: Any,
        kwargs: Any,
        content: Any,
        what: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        def mutate(cursor: Any) -> None:
            cursor.getText().insertTextContent(cursor, content, False)

        err, recorded = insert_at_target(
            ctx,
            kwargs,
            mutate,
            what=what,
            replace_match=False,
        )
        if err is not None:
            return err
        if recorded:
            flag_tracked(result)
        return result

    def _insert_bibliography_cite(self, ctx: Any, kwargs: Any) -> dict[str, Any]:
        pairs = collect_bibliography_field_pairs(kwargs)
        identifier = str(pairs.get("Identifier") or "")
        if not identifier:
            return self._tool_error(
                "Bibliography cite needs identifier or text (used as Identifier)."
            )

        doc = ctx.doc
        field = doc.createInstance(_BIB_CITE_SERVICE)
        # Fields must be set on the descriptor before insert. A plain tuple is
        # dropped; set_bibliography_field_values uses a typed Any via uno.invoke.
        set_bibliography_field_values(field, pairs)
        return self._insert_kept(
            ctx,
            kwargs,
            field,
            "the bibliography cite",
            {
                "status": "ok",
                "message": "Added bibliography cite '%s'" % identifier,
                "kind": "bibliography",
                "identifier": identifier,
                "fields": pairs,
            },
        )
