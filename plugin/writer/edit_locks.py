# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pre-write refusals for Writer ranges, and the range inventory behind them.

``inventory_range_objects`` lists the non-text objects, section boundaries,
direct page breaks, and formatted tables that a range holds.
``range_replace_lock``, ``section_lock``, and ``plain_text_blockers`` turn that
inventory into an ``EditLock`` or a refusal before a write starts.

``open_edge_paragraph`` makes room for an insert at the start or end of a body that begins or
ends with an index or protected section.

This module also holds the hidden/protected-section checks for
``full_document``, the value/formula table-cell guard, and the pending
tracked-change check for untracked rewrites. Here "lock" means a refusal
record, not a thread lock.
"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any, Iterator, NamedTuple, Sequence

from plugin.doc.text_helpers import (
    METADATA_FIELD_SERVICE,
    TrackedDeletions,
    enumerable_range,
    go_right,
    held_redlines,
    is_whole_text,
    iter_elements,
    iter_portions,
    iter_xtext_paragraphs,
    nested_portions,
    redline_bounds,
    visible_portions,
)
from plugin.framework.errors import ToolExecutionError, make_tool_error, uno_read
from plugin.framework.uno_context import supports_service, uno_same
from . import field_restore, html_import_prep, html_import_styles, html_ruby, image_placeholders, record_changes
from .math.html_math_segment import html_fragment_contains_mixed_math, math_placeholders
from .math.math_mml_export import is_math_embed
from .table_nesting import ensure_beginning_paragraph


def sections_at(cursor: Any) -> list[Any]:
    """Return the TextSection chain at *cursor* (a cursor, paragraph or table), innermost first."""
    out: list[Any] = []
    section = uno_read(lambda: cursor.getPropertyValue("TextSection"), None)
    while section is not None:
        out.append(section)
        cur_sec: Any = section
        section = uno_read(lambda: cur_sec.getParentSection(), None)
    return out


def enclosing_index(element: Any) -> Any | None:
    """The document index (such as a TOC) holding *element* (a paragraph, table or text range), or None."""
    # DocumentIndex climbs to the enclosing index (SwXTextSection, unosect.cxx
    # WID_SECT_DOCUMENT_INDEX), so the innermost section answers for the whole chain.
    sections = sections_at(element)
    return sections[0].getPropertyValue("DocumentIndex") if sections else None


def _host_text(text: Any) -> Any:
    """Outermost XText holding *text*: walks ``ParentText`` up through ``SwXCell`` and ``SwXTextFrame``; None for a page-anchored frame.

    (``SwXCell::getPropertyValue`` in ``sw/source/core/unocore/unotbl.cxx`` and
    ``SwXFrame::getPropertyValue`` in ``sw/source/core/unocore/unoframe.cxx``.)
    """
    while text is not None and text.getImplementationName() in ("SwXCell", "SwXTextFrame"):
        text = text.getPropertyValue("ParentText")
    return text


def in_header_footer(text: Any) -> bool:
    """Return True when *text* lives inside a Writer header or footer.

    Walks ``ParentText`` up through table cells and text frames
    (``SwXCell::getPropertyValue`` in ``sw/source/core/unocore/unotbl.cxx`` and
    ``SwXFrame::getPropertyValue`` in ``sw/source/core/unocore/unoframe.cxx``).
    A page-anchored frame has ``ParentText == None`` and counts as body.
    """
    host = _host_text(text)
    return host is not None and host.getImplementationName() == "SwXHeadFootText"


def _iter_body_sections(model: Any) -> Iterator[tuple[str, Any]]:
    """Yield ``(name, section)`` for each text section outside headers and footers.

    A section in a table cell or text frame belongs to the text that holds the
    table or frame anchor (``ParentText`` via ``SwXCell::getPropertyValue`` in
    ``sw/source/core/unocore/unotbl.cxx`` and ``SwXFrame::getPropertyValue``
    in ``sw/source/core/unocore/unoframe.cxx``). A frame anchored to a page
    number has no parent text, so its sections count as body sections. Checking
    the implementation name rather than ``TextSection`` handles table-only body
    sections whose anchor text is ``SwXBodyText``.
    """
    sections = model.getTextSections()
    for name in sections.getElementNames():
        section = sections.getByName(name)
        if not in_header_footer(section.getAnchor().getText()):
            yield name, section


def raise_if_hidden_section(model: Any) -> None:
    """Refuse full_document when the document has any hidden or conditional body section.

    A full read returns hidden section text, and importing that HTML back
    creates a visible section instead. Also ``SwXTextCursor::gotoStart``
    (``sw/source/core/unocore/unoobj.cxx``) skips a leading hidden section,
    leaving it in place while overwriting what follows. Also covers a section
    whose condition currently shows it (``IsVisible=False``), because the
    rewrite would drop the condition and LibreOffice aborts when such a
    section starts the body and is deleted (reproduces in pure UNO: paragraph before
    the section, select all, ``setString("")``).
    """
    hidden_names = [
        name for name, sec in _iter_body_sections(model)
        if not sec.getPropertyValue("IsVisible")
    ]
    if hidden_names:
        names = ", ".join(repr(n) for n in hidden_names)
        raise ToolExecutionError(
            f"Document has hidden or conditional sections ({names}) that target='full_document' would delete, reveal or skip over; "
            "nothing was changed. Edit the text outside them with target='search' (old_content, or anchors that do not span a hidden section). "
            "Only if the user wants them replaced, make them unconditionally visible first with section_set_visibility (visible=true).",
            code="HIDDEN_SECTION",
        )


def raise_if_protected_sections(model: Any) -> None:
    """Refuse full_document when it would delete a protected body section.

    Index sections are left to the DOCUMENT_INDEX refusal in apply_content. A
    read-then-write brings a protected section back unprotected, and Writer
    refuses the same edit by hand (``SwPaM::HasReadonlySel``,
    ``sw/source/core/crsr/pam.cxx``).
    """
    names = [
        name for name, section in _iter_body_sections(model)
        if section.getPropertyValue("IsProtected") and section.getPropertyValue("DocumentIndex") is None
    ]
    if names:
        raise ToolExecutionError(
            "Document has protected section(s) %s and target='full_document' would replace them without their protection; "
            "nothing was changed. Edit the text outside them with target='search' (old_content, or anchors that do not span a protected section). "
            "Only if the user wants the protected text replaced, unprotect it first with section_set_protection."
            % ", ".join(repr(n) for n in names),
            code="PROTECTED_SECTION",
        )


class EditLock(NamedTuple):
    """Why an edit must not happen: error code, what is locked (section name or cell list), model-facing message."""

    code: str
    subject: str
    message: str

    def error(self) -> dict[str, Any]:
        return make_tool_error(self.message, code=self.code)


def append_locked_matches_note(res: dict[str, Any], locks: Sequence[EditLock]) -> None:
    """Append the skipped-locked-matches note to an ok tool response when *locks* is non-empty."""
    if res.get("status") != "ok" or not locks:
        return
    subjects = ", ".join(repr(n) for n in dict.fromkeys(lock.subject for lock in locks))
    if all(lock.code in ("PROTECTED_SECTION", "LINKED_SECTION", "CELLS_PROTECTED") for lock in locks):
        note = f" {len(locks)} more match(es) are in protected or linked content ({subjects}) and were not changed."
    else:
        note = f" {len(locks)} more match(es) could not be replaced ({subjects}) and were not changed."
    res["message"] = res.get("message", "").rstrip() + note


class RangeObject(NamedTuple):
    """One non-text object or section hazard found inside a text range.

    ``kind`` is a stable category for callers:
    - Inline/anchored objects: ``comment``, ``bookmark`` (range bookmark),
      ``point_bookmark`` (collapsed bookmark), ``footnote``, ``field``, ``form_field``,
      ``content_control``, ``frame``, ``chart``, ``shape``, ``image``, ``math``,
      ``reference_mark``, ``index_mark``, ``metadata``, ``ruby``, ``page_break``,
      ``formatted_table``.
    - Always-blocking section hazards: ``index`` (protected index at an endpoint),
      ``protected_section``, ``linked_section`` (at an endpoint).
    - Replace-only section hazards (enforced when ``replacing=True``): ``replace_index``
      (an unprotected index at an endpoint, or any index enclosed by the range),
      ``hidden_section``, ``enclosed_linked_section``, ``section_boundary``,
      ``nested_section`` (plain section whose parent section surrounds the range),
      ``formatted_section`` (under ``full_document=True``, endpoint section with columns or indents),
      ``enclosed_formatted_section`` (wholly enclosed section with columns or indents, refused under
      ``full_document=True`` or ``check_enclosed_formatted_sections=True``).
    - Informational only (recorded in the inventory, does not block on its own):
      ``enclosed_section`` (unprotected, visible, unlinked plain section wholly
      enclosed by the range, including a nested one whose parent is also wholly enclosed).

    ``label`` names the object for tool messages; ``name`` names the underlying
    object, section or field title when known, and for ``form_field`` it is the
    portion type.
    """

    kind: str
    label: str
    name: str
    code: str


_TEXT_AND_MARKER_PORTIONS = frozenset(("Text", "SoftPageBreak", "Redline", "LineBreak"))
FORM_FIELD_PORTIONS = frozenset(("TextFieldStart", "TextFieldSeparator", "TextFieldEnd", "TextFieldStartEnd"))
# SwXTextPortion::getString (sw/source/core/unocore/unoport.cxx) expands a
# checkbox or drop-down (TextFieldStartEnd) via sw::mark::ExpandFieldmark
# (sw/source/core/text/itrform2.cxx), whereas OutASC_SwTextNode
# (sw/source/filter/ascii/ascatr.cxx) removes CH_TXT_ATR_FORMELEMENT from
# range.getString().
ZERO_RANGE_TEXT_PORTIONS = frozenset(("TextFieldStartEnd",))


def refuse_form_field_in_ranges(ranges: Sequence[Any], message: str) -> None:
    """Raise ``OBJECT_IN_REPLACE_RANGE`` if any range in *ranges* holds a checkbox or drop-down."""
    if any(record_changes.range_portions(rng, ZERO_RANGE_TEXT_PORTIONS) for rng in ranges):
        raise ToolExecutionError(message, code="OBJECT_IN_REPLACE_RANGE")


MCP_BOOKMARK_PREFIX = "_mcp_"
_EXEMPT_BOOKMARK_NAMES = frozenset(("_GoBack",))
CROSSREF_BOOKMARK_PREFIXES = ("__RefHeading__", "__RefNumPara__")


def is_mcp_bookmark_name(name: str) -> bool:
    """True for WriterAgent's session-only ``_mcp_`` heading-locator bookmarks."""
    return name.startswith(MCP_BOOKMARK_PREFIX)


def is_exempt_bookmark_name(name: str) -> bool:
    """True for bookmarks a replace may delete or move without refusing.

    These are WriterAgent's ``_mcp_`` heading locators (session-only; get_tree re-creates them)
    and Word's transient ``_GoBack`` last-edit bookmark. DOCX import keeps ``_GoBack`` as a real
    bookmark (sw/qa/extras/ooxmlexport/ooxmlexport20.cxx), Word regenerates it, and nothing
    references it.
    """
    return is_mcp_bookmark_name(name) or name in _EXEMPT_BOOKMARK_NAMES
BLOCKING_BREAK_TYPES = frozenset((
    "PAGE_BEFORE",
    "PAGE_AFTER",
    "PAGE_BOTH",
    "COLUMN_BEFORE",
    "COLUMN_AFTER",
    "COLUMN_BOTH",
))
BREAK_CHECK_PROPS = ("BreakType", "PageDescName", "PageNumberOffset")
_SECTION_LOCK_KINDS = frozenset((
    "index",
    "replace_index",
    "protected_section",
    "hidden_section",
    "linked_section",
    "enclosed_linked_section",
    "section_boundary",
    "nested_section",
    "formatted_section",
    "enclosed_formatted_section",
    "enclosed_section",
))


_HORI_LEFT = 3  # text::HoriOrientation::LEFT (StarWriter HTML import default)
HORI_FULL = 6  # text::HoriOrientation::FULL (TextTable.initialize default)
PARA_ADJUST_LEFT = 0
PARA_ADJUST_START = 5  # SvxAdjust::ParaStart (include/editeng/svxenum.hxx:79)
_IMPORT_DEFAULT_BORDER = 18  # 0.18 mm (~0.5 pt) thin line set by TextTable.initialize
# SwHTMLParser::InsertTableContents (sw/source/filter/html/htmltab.cxx) creates every <td>
# paragraph in this pool style (SwPoolFormatId::COLL_TABLE); a <th> paragraph gets Table Heading.
TD_PARA_STYLE = "Table Contents"


def direct_break_label(kind_tag: str, val: str) -> str:
    return f"page/column break ({val})" if kind_tag == "break" else f"page-style break ({val!r})"


def direct_page_break(elem: Any) -> tuple[str, str] | None:
    """Return ``("break", value)`` or ``("page", name)`` when *elem* has a direct break or page style.

    Paragraphs inherit ``BreakType`` and ``PageDescName`` from their style (``SwXParagraph`` reads
    the item set with parent lookup, ``sw/source/core/unocore/unoparagraph.cxx:466``), and
    paragraph styles survive write-back, so only ``DIRECT_VALUE`` is a loss. ``TextTable`` has
    no ``XPropertyState`` and no style-inherited break, so its values are always direct.
    """
    has_state = not supports_service(elem, "com.sun.star.text.TextTable")
    bt_direct = (
        not has_state
        or uno_read(lambda: elem.getPropertyState("BreakType").value, "") == "DIRECT_VALUE"
    )
    if bt_direct:
        bt = uno_read(lambda: elem.getPropertyValue("BreakType").value, "")
        if isinstance(bt, str) and bt in BLOCKING_BREAK_TYPES:
            return ("break", bt)
    pd_direct = (
        not has_state
        or uno_read(lambda: elem.getPropertyState("PageDescName").value, "") == "DIRECT_VALUE"
    )
    if pd_direct:
        pd = uno_read(lambda: elem.getPropertyValue("PageDescName"), "")
        if isinstance(pd, str) and pd:
            return ("page", pd)
    return None


def raise_if_breaks_dropped(paragraphs: Sequence[Any]) -> None:
    """Refuse a write that loses the direct break or page style of any of *paragraphs*."""
    labels = [direct_break_label(*brk) for para in paragraphs if (brk := direct_page_break(para)) is not None]
    if labels:
        code = "OBJECT_IN_REPLACE_RANGE"
        raise ToolExecutionError(
            object_lock_message(", ".join(dict.fromkeys(labels)), code=code, dropped_break=True),
            code=code,
        )


def _has_border_line(line: Any) -> bool:
    if line is None:
        return False
    outer = uno_read(lambda: line.OuterLineWidth, 0)
    inner = uno_read(lambda: line.InnerLineWidth, 0)
    return (isinstance(outer, int) and outer > _IMPORT_DEFAULT_BORDER) or (
        isinstance(inner, int) and inner > 0
    )


def _uno_prop(obj: Any, prop: str, default: Any) -> Any:
    return uno_read(lambda: obj.getPropertyValue(prop), default)


def _cell_has_formatting(tbl: Any, cell_name: str) -> bool:
    cell = uno_read(lambda: tbl.getCellByName(cell_name), None)
    if cell is None:
        return False
    if uno_read(lambda: cell.getType().value, "") in ("VALUE", "FORMULA"):
        return True
    cell_bc = _uno_prop(cell, "BackColor", -1)
    if isinstance(cell_bc, int) and cell_bc != -1:
        return True
    if any(
        _has_border_line(_uno_prop(cell, bp, None))
        for bp in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
    ):
        return True
    for para in iter_elements(uno_read(lambda: cell.createEnumeration(), None)):
        if supports_service(para, "com.sun.star.text.TextTable"):
            return True
        pstyle = _uno_prop(para, "ParaStyleName", "")
        if isinstance(pstyle, str) and pstyle and pstyle not in (TD_PARA_STYLE, "Standard"):
            return True
        padj = _uno_prop(para, "ParaAdjust", PARA_ADJUST_LEFT)
        if isinstance(padj, int) and padj not in (PARA_ADJUST_LEFT, PARA_ADJUST_START):
            return True
    return False


def table_has_formatting(tbl: Any) -> bool:
    """True when *tbl* has formatting or cell types that our HTML write-back drops.

    A table written by our own HTML import (and plain 1-row ``TextTable.initialize`` tables with
    default 0.05pt borders) reads back with ``HoriOrient`` LEFT/FULL, ``Table Contents``/``Standard``
    cell style, ``ParaAdjust`` LEFT/ParaStart, no background/margins/breaks/repeat-header, and
    TEXT/EMPTY cells, so those pass; anything richer loses formatting on write-back.
    """
    if uno_read(lambda: tbl.getPropertyValue("RepeatHeadline"), False) is True:
        return True
    hrc = uno_read(lambda: tbl.getPropertyValue("HeaderRowCount"), 0)
    if isinstance(hrc, int) and hrc > 0:
        return True
    tpl = uno_read(lambda: tbl.getPropertyValue("TableTemplateName"), "")
    if isinstance(tpl, str) and tpl:
        return True
    bc = uno_read(lambda: tbl.getPropertyValue("BackColor"), -1)
    if isinstance(bc, int) and bc != -1:
        return True
    if uno_read(lambda: tbl.getPropertyValue("KeepTogether"), False) is True:
        return True
    if uno_read(lambda: tbl.getPropertyValue("Split"), True) is False:
        return True
    for margin_prop in ("TopMargin", "BottomMargin", "LeftMargin", "RightMargin"):
        margin = uno_read(lambda: tbl.getPropertyValue(margin_prop), 0)
        if isinstance(margin, int) and margin > 0:
            return True
    ho = uno_read(lambda: tbl.getPropertyValue("HoriOrient"), HORI_FULL)
    if isinstance(ho, int) and ho not in (_HORI_LEFT, HORI_FULL):
        return True
    tb = uno_read(lambda: tbl.getPropertyValue("TableBorder2"), None)
    if tb is not None:
        default_lines: tuple[Any, ...] = ()
        lines = uno_read(
            lambda: (tb.TopLine, tb.BottomLine, tb.LeftLine, tb.RightLine, tb.HorizontalLine, tb.VerticalLine),
            default_lines,
        )
        if any(_has_border_line(line) for line in lines):
            return True
    cell_names: list[Any] = uno_read(lambda: list(tbl.getCellNames()), [])
    rows = uno_read(lambda: tbl.getRows().getCount(), 0)
    cols = uno_read(lambda: tbl.getColumns().getCount(), 0)
    if isinstance(rows, int) and rows > 0 and (not isinstance(cols, int) or cols <= 0 or len(cell_names) != rows * cols):
        return True
    return any(_cell_has_formatting(tbl, cell_name) for cell_name in cell_names)


def _table_formatting_object(tbl: Any) -> RangeObject | None:
    if not table_has_formatting(tbl):
        return None
    tbl_name = uno_read(lambda: str(tbl.getName() or ""), "")
    label = f"formatted table {tbl_name!r}" if tbl_name else "formatted table"
    return RangeObject("formatted_table", label, tbl_name, "OBJECT_IN_REPLACE_RANGE")


def _classify_frame_content(obj: Any) -> RangeObject:
    """Classify one UNO object from a ``Frame`` portion or paragraph content enumeration."""
    name = uno_read(lambda: str(obj.getName() or ""), "")
    if supports_service(obj, "com.sun.star.text.TextGraphicObject"):
        label = f"picture {name!r} (Frame)" if name else "picture (Frame)"
        return RangeObject("image", label, name, "OBJECT_IN_REPLACE_RANGE")
    if supports_service(obj, "com.sun.star.text.TextEmbeddedObject"):
        if is_math_embed(obj):
            label = f"formula {name!r} (Frame)" if name else "formula (Frame)"
            return RangeObject("math", label, name, "OBJECT_IN_REPLACE_RANGE")
        label = f"chart or embedded object {name!r} (Frame)" if name else "chart or embedded object (Frame)"
        return RangeObject("chart", label, name, "OBJECT_IN_REPLACE_RANGE")
    if supports_service(obj, "com.sun.star.text.TextFrame"):
        label = f"frame {name!r} (Frame)" if name else "frame (Frame)"
        return RangeObject("frame", label, name, "OBJECT_IN_REPLACE_RANGE")
    if supports_service(obj, "com.sun.star.drawing.Shape"):
        label = f"drawing shape {name!r} (Frame)" if name else "drawing shape (Frame)"
        return RangeObject("shape", label, name, "OBJECT_IN_REPLACE_RANGE")
    label = f"anchored frame {name!r} (Frame)" if name else "anchored frame (Frame)"
    return RangeObject("frame", label, name, "OBJECT_IN_REPLACE_RANGE")


def note_label(note: Any) -> str:
    """Return ``"footnote 1"`` / ``"endnote i"`` (or ``"a footnote"`` / ``"an endnote"`` when empty) for *note*.

    An endnote also supports ``com.sun.star.text.Endnote`` (``g_ServicesFootnote`` /
    ``g_nServicesEndnote`` in ``sw/source/core/unocore/unoftn.cxx``). Call before deleting the
    anchor, because ``SwTextNode::EraseText`` renumbers surviving automatic notes.
    """
    kind = "endnote" if supports_service(note, "com.sun.star.text.Endnote") else "footnote"
    mark = uno_read(lambda: note.getAnchor().getString().strip(), "")
    if mark:
        return f"{kind} {mark}"
    return "an endnote" if kind == "endnote" else "a footnote"


def classify_portion(portion: Any, kind: str, *, single_paragraph: bool = False) -> list[RangeObject]:
    """Classify one non-text ``TextPortion`` into zero or more ``RangeObject`` entries."""
    if not kind or kind in _TEXT_AND_MARKER_PORTIONS:
        return []
    if kind in ("Annotation", "AnnotationEnd"):
        author = uno_read(lambda: str(portion.getPropertyValue("TextField").getPropertyValue("Author") or ""), "")
        label = f"comment by {author!r} ({kind})" if author else f"comment ({kind})"
        return [RangeObject("comment", label, author, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Bookmark":
        bm_name = uno_read(lambda: str(portion.getPropertyValue("Bookmark").getName() or ""), "")
        if is_exempt_bookmark_name(bm_name):
            return []
        # CrossRefHeadingBookmark / CrossRefNumItemBookmark survive single-paragraph deletes
        # in Writer (isDeleteMark in sw/source/core/doc/docbm.cxx:1025-1029: bDeleteMark = &rStt != &rEnd).
        if single_paragraph and bm_name.startswith(CROSSREF_BOOKMARK_PREFIXES):
            return []
        is_collapsed = bool(uno_read(lambda: portion.getPropertyValue("IsCollapsed"), False))
        bm_kind = "point_bookmark" if is_collapsed else "bookmark"
        label = f"bookmark {bm_name!r} (Bookmark)" if bm_name else "bookmark (Bookmark)"
        return [RangeObject(bm_kind, label, bm_name, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Footnote":
        fn = uno_read(lambda: portion.getPropertyValue("Footnote"), None)
        is_endnote = fn is not None and supports_service(fn, "com.sun.star.text.Endnote")
        label = "endnote (Footnote)" if is_endnote else "footnote or endnote (Footnote)"
        return [RangeObject("footnote", label, note_label(fn) if fn is not None else "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "TextField":
        tf = uno_read(lambda: portion.getPropertyValue("TextField"), None)
        if tf is not None and supports_service(tf, METADATA_FIELD_SERVICE):
            return [RangeObject("metadata", "metadata field (MetadataField)", "", "OBJECT_IN_REPLACE_RANGE")]
        title = field_restore.restorable_field_title(tf)
        label = f"field {title!r} (TextField)" if title else "field (TextField)"
        return [RangeObject("field", label, title, "OBJECT_IN_REPLACE_RANGE")]
    if kind in FORM_FIELD_PORTIONS:
        return [RangeObject("form_field", f"form field ({kind})", kind, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "ContentControl":
        return [RangeObject("content_control", "content control (ContentControl)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "ReferenceMark":
        rm_name = uno_read(lambda: str(portion.getPropertyValue("ReferenceMark").getName() or ""), "")
        label = f"reference mark {rm_name!r} (ReferenceMark)" if rm_name else "reference mark (ReferenceMark)"
        return [RangeObject("reference_mark", label, rm_name, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "DocumentIndexMark":
        return [RangeObject("index_mark", "index mark (DocumentIndexMark)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "InContentMetadata":
        return [RangeObject("metadata", "metadata field (InContentMetadata)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Ruby":
        return [RangeObject("ruby", "ruby annotation (Ruby)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Frame":
        contents = uno_read(lambda: portion.createContentEnumeration("com.sun.star.text.TextContent"), None)
        objs = [_classify_frame_content(obj) for obj in iter_elements(contents) if obj is not None]
        return objs or [RangeObject("frame", "anchored frame (Frame)", "", "OBJECT_IN_REPLACE_RANGE")]
    return [RangeObject(kind.lower(), f"{kind} ({kind})", "", "OBJECT_IN_REPLACE_RANGE")]


def portion_only_at_char_frames(portion: Any) -> bool:
    """True when a Frame portion holds at least one anchored object and every one is AT_CHARACTER.

    An at-character Frame portion lists only its own object (``SwXParaFrameEnumerationImpl``,
    ``sw/source/core/unocore/unoobj2.cxx``).
    """
    contents = portion.createContentEnumeration("com.sun.star.text.TextContent")
    saw_any = False
    for obj in iter_elements(contents):
        saw_any = True
        if obj.getPropertyValue("AnchorType").value != "AT_CHARACTER":
            return False
    return saw_any


def _is_linked(sec: Any) -> bool:
    """True when *sec* is a file or DDE link, so a link update overwrites its content."""
    return bool(
        uno_read(lambda: sec.getPropertyValue("FileLink").FileURL, "")
        or uno_read(lambda: sec.getPropertyValue("DDECommandType"), "")
    )


def _inventory_range_sections(doc: Any, text_range: Any) -> list[RangeObject]:
    """List section and document-index hazards touched, crossed, or enclosed by *text_range*.

    The enclosed check compares only sections in *text_range*'s own text
    (``uno_same(anchor.getText(), text)``), so a protected section inside a table cell or
    frame wholly inside a body selection is not caught here.
    """
    if doc is None or uno_read(lambda: doc.getTextSections().hasElements(), False) is not True:
        return []
    start = uno_read(lambda: text_range.getStart(), None)
    end = uno_read(lambda: text_range.getEnd(), None)
    if start is None or end is None:
        return []
    out: list[RangeObject] = []
    seen: set[tuple[str, str]] = set()

    def _add(obj: RangeObject) -> None:
        key = (obj.kind, obj.name)
        if key not in seen:
            seen.add(key)
            out.append(obj)

    def _index_name(doc_idx: Any, fallback: str) -> str:
        return uno_read(lambda: str(doc_idx.getName() or ""), "") or fallback

    def _section_has_layout(sec: Any) -> bool:
        cols = uno_read(lambda: sec.getPropertyValue("TextColumns").getColumnCount(), 0)
        if isinstance(cols, int) and cols > 1:
            return True
        return any(
            isinstance(val, int) and val != 0
            for val in (
                _uno_prop(sec, prop, 0)
                for prop in ("SectionLeftMargin", "SectionRightMargin")
            )
        )

    start_secs = sections_at(start)
    end_secs = sections_at(end)
    for section in (*start_secs, *end_secs):
        name = section.getName()
        doc_idx = uno_read(lambda: section.getPropertyValue("DocumentIndex"), None)
        is_prot = bool(uno_read(lambda: section.getPropertyValue("IsProtected"), False))
        # Read IsVisible (WID_SECT_VISIBLE = !IsHidden(), unosect.cxx) rather than
        # IsCurrentlyVisible so conditional sections are also guarded even when currently shown:
        # their condition can flip.
        is_vis = bool(uno_read(lambda: section.getPropertyValue("IsVisible"), True))
        # Kinds that lock every caller (protected, linked) come before hidden_section, which
        # locks only replacements, so a hidden section still reports its stronger lock.
        if is_prot:
            if doc_idx is not None:
                _add(RangeObject("index", f"index {name!r}", name, "PROTECTED_SECTION"))
            else:
                _add(RangeObject("protected_section", f"protected section {name!r}", name, "PROTECTED_SECTION"))
        elif _is_linked(section):
            _add(RangeObject("linked_section", f"linked section {name!r}", name, "LINKED_SECTION"))
        elif not is_vis:
            _add(RangeObject("hidden_section", f"hidden section {name!r}", name, "HIDDEN_SECTION"))
        elif doc_idx is not None:
            idx_name = _index_name(doc_idx, name)
            _add(RangeObject("replace_index", f"index {idx_name!r}", idx_name, "DOCUMENT_INDEX"))
        if _section_has_layout(section):
            _add(RangeObject("formatted_section", f"section {name!r}", name, "SECTION_BOUNDARY"))

    text = uno_read(lambda: text_range.getText(), None)
    if text is None or uno_read(lambda: text.compareRegionStarts(start, end), 0) == 0:
        return out

    start_names = [s.getName() for s in start_secs]
    end_names = [s.getName() for s in end_secs]
    sections = doc.getTextSections()
    for name in sections.getElementNames():
        section = sections.getByName(name)
        anchor = uno_read(lambda: section.getAnchor(), None)
        if anchor is None:
            continue
        if not (
            uno_same(anchor.getText(), text)
            and uno_read(lambda: text.compareRegionStarts(start, anchor) >= 0, False)
            and uno_read(lambda: text.compareRegionEnds(end, anchor) <= 0, False)
        ):
            continue
        doc_idx = uno_read(lambda: section.getPropertyValue("DocumentIndex"), None)
        is_prot = bool(uno_read(lambda: section.getPropertyValue("IsProtected"), False))
        # Same deliberate IsVisible check as above for conditional sections.
        is_vis = bool(uno_read(lambda: section.getPropertyValue("IsVisible"), True))
        # Kinds that lock every caller (protected) come before replace-only hidden_section
        # so a hidden protected section still reports PROTECTED_SECTION.
        if doc_idx is not None:
            idx_name = _index_name(doc_idx, name)
            _add(RangeObject("replace_index", f"index {idx_name!r}", idx_name, "DOCUMENT_INDEX"))
        elif is_prot:
            _add(RangeObject("protected_section", f"protected section {name!r}", name, "PROTECTED_SECTION"))
        elif not is_vis:
            _add(RangeObject("hidden_section", f"hidden section {name!r}", name, "HIDDEN_SECTION"))
        elif _is_linked(section):
            _add(RangeObject("enclosed_linked_section", f"linked section {name!r}", name, "LINKED_SECTION"))
        elif name not in start_names and name not in end_names:
            # A nested plain section whose parent surrounds the range would be deleted while
            # its outer section survives; when its parent is also wholly enclosed (e.g.
            # Select-All over an unprotected body), both stay informational so whole-body
            # replacement still succeeds. Keep layout independent of nested_section so
            # nested_section continues to block search/selection replaces.
            parent = uno_read(lambda: section.getParentSection(), None)
            if parent is not None and uno_read(
                lambda: parent.getName() in start_names and parent.getName() in end_names, False
            ):
                _add(RangeObject("nested_section", f"nested section {name!r}", name, "SECTION_BOUNDARY"))
            else:
                _add(RangeObject("enclosed_section", f"section {name!r}", name, "SECTION_BOUNDARY"))
            if _section_has_layout(section):
                _add(RangeObject("enclosed_formatted_section", f"section {name!r}", name, "SECTION_BOUNDARY"))

    if start_names != end_names:
        reported_names = {
            obj.name for obj in out if obj.kind not in ("formatted_section", "enclosed_formatted_section")
        }
        for sec_name in dict.fromkeys((*start_names, *end_names)):
            if (sec_name in start_names) != (sec_name in end_names) and sec_name not in reported_names:
                _add(RangeObject("section_boundary", f"section {sec_name!r}", sec_name, "SECTION_BOUNDARY"))
    return out


def range_elements(text_range: Any) -> list[Any]:
    """Return the top-level paragraph/table elements enclosed by *text_range*."""
    # A whole text is never treated as collapsed, because an empty cell has start == end.
    if not is_whole_text(text_range) and uno_read(
        lambda: text_range.getText().compareRegionStarts(text_range.getStart(), text_range.getEnd()) == 0,
        False,
    ):
        return []
    # A range that cannot be rebound (SwXBodyText::createXTextCursorByRangeImpl, unotext.cxx,
    # raises when the point lies outside the body) enumerates itself.
    source = uno_read(lambda: enumerable_range(text_range), None)
    if source is None:
        source = text_range
    enum = uno_read(lambda: source.createEnumeration(), None)
    return [] if enum is None else list(iter_elements(enum))




def _inventory_range_portions(
    text_range: Any,
    *,
    recurse_tables: bool = False,
    include_paragraph_anchored: bool = False,
    check_table_formatting: bool = False,
    include_paragraph_breaks: bool = False,
    expected_block_count: int | None = None,
) -> list[RangeObject]:
    """List non-text portions (and optionally paragraph-anchored objects) inside *text_range*."""
    elems = range_elements(text_range)
    if not elems:
        return []
    single_para = len(elems) == 1 and not supports_service(elems[0], "com.sun.star.text.TextTable")
    count_mismatch = expected_block_count is not None and expected_block_count != len(elems)
    partial_last_keeps_break: bool | None = None
    out: list[RangeObject] = []
    for idx, elem in enumerate(elems):
        if supports_service(elem, "com.sun.star.text.TextTable"):
            if idx > 0:
                # HTML import restores direct breaks on paragraphs (verified post-import by
                # ``host_para_props.raise_if_direct_breaks_lost``), never on TextTables.
                brk = direct_page_break(elem)
                if brk is not None:
                    kind_tag, val = brk
                    out.append(
                        RangeObject("page_break", direct_break_label(kind_tag, val), val, "OBJECT_IN_REPLACE_RANGE")
                    )
            if check_table_formatting:
                tbl_obj = _table_formatting_object(elem)
                if tbl_obj is not None:
                    out.append(tbl_obj)
            if recurse_tables:
                cell_names: list[Any] = uno_read(lambda: list(elem.getCellNames()), [])
                for cell_name in cell_names:
                    cell = uno_read(lambda: elem.getCellByName(cell_name), None)
                    if cell is not None:
                        out.extend(
                            _inventory_range_portions(
                                cell,
                                recurse_tables=True,
                                include_paragraph_anchored=include_paragraph_anchored,
                            )
                        )
            continue
        if idx > 0 and (include_paragraph_breaks or count_mismatch):
            # Inline replacements join every covered paragraph into paragraph 0, and a block
            # replacement whose block count differs from the match cannot pair paragraph 2+
            # (except a partial last paragraph when >= 2 blocks remain and rejoin its tail).
            skip_partial_last = False
            if not include_paragraph_breaks and expected_block_count is not None and expected_block_count >= 2 and idx == len(elems) - 1:
                if partial_last_keeps_break is None:
                    partial_last_keeps_break = not range_paragraph_edges(text_range)[1]
                skip_partial_last = partial_last_keeps_break
            if not skip_partial_last:
                brk = direct_page_break(elem)
                if brk is not None:
                    kind_tag, val = brk
                    out.append(
                        RangeObject("page_break", direct_break_label(kind_tag, val), val, "OBJECT_IN_REPLACE_RANGE")
                    )
        p_enum = uno_read(lambda: elem.createEnumeration(), None)
        for portion in iter_elements(p_enum):
            kind = str(uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") or "")
            if kind and kind not in _TEXT_AND_MARKER_PORTIONS:
                out.extend(classify_portion(portion, kind, single_paragraph=single_para))
                inner_enum = uno_read(lambda: nested_portions(portion, kind), None)
                if inner_enum is not None:
                    for inner, inner_kind in iter_portions(inner_enum):
                        if inner_kind and inner_kind not in _TEXT_AND_MARKER_PORTIONS:
                            out.extend(classify_portion(inner, inner_kind, single_paragraph=single_para))
        if include_paragraph_anchored:
            contents = uno_read(
                lambda: elem.createContentEnumeration("com.sun.star.text.TextContent"),
                None,
            )
            for obj in iter_elements(contents):
                if obj is not None:
                    out.append(_classify_frame_content(obj))
    return out


def inventory_range_objects(
    doc: Any,
    text_range: Any,
    *,
    check_sections: bool = True,
    check_portions: bool = True,
    recurse_tables: bool = False,
    include_paragraph_anchored: bool = False,
    check_table_formatting: bool = False,
    include_paragraph_breaks: bool = False,
    expected_block_count: int | None = None,
) -> list[RangeObject]:
    """Return every non-text object and section hazard held by *text_range* in order.

    This is the single inventory owner shared across all Writer replace paths (anchors,
    ``old_content``, regex, selection, ``full_document``, and ``table_set_cell``) and table
    empty-cell checks. Pass ``include_paragraph_anchored=True`` to also list ``AT_PARAGRAPH``
    objects via ``SwXParagraph::createContentEnumeration``. Direct page/column/page-style
    breaks on ``TextTable`` elements are always checked from the second element onward.
    Direct paragraph breaks from the second element onward are included when
    ``include_paragraph_breaks=True`` (inline content that joins paragraphs) or when
    ``expected_block_count`` differs from the range's element count (``all_matches`` block
    pre-skip; ``0`` means no replacement paragraph can be paired when the content has a
    table, so every paragraph break on element 2+ is listed); block writes verify
    paragraph-break restoration post-import via ``host_para_props.raise_if_direct_breaks_lost``, and
    table-cell callers (``plain_text_blockers``, ``guard_value_or_formula_cell``,
    empty-table-shell checks) rely on Writer ignoring page breaks inside table cells
    (``PageInsertBreak``). Pass ``check_table_formatting=True`` to include formatted tables.
    Objects nested in content controls, in-content metadata, and metadata fields are listed
    after their container.
    """
    items: list[RangeObject] = []
    if check_sections:
        items.extend(_inventory_range_sections(doc, text_range))
    if check_portions:
        items.extend(
            _inventory_range_portions(
                text_range,
                recurse_tables=recurse_tables,
                include_paragraph_anchored=include_paragraph_anchored,
                check_table_formatting=check_table_formatting,
                include_paragraph_breaks=include_paragraph_breaks,
                expected_block_count=expected_block_count,
            )
        )
    return items


def note_labels_in(doc: Any, text_range: Any) -> list[str]:
    """Return ``note_label`` for every footnote or endnote anchored in *text_range*, in document order.

    Uses ``inventory_range_objects`` (one inventory owner), so notes nested in content controls,
    in-content metadata, metadata fields, and table cells are listed exactly as
    ``range_replace_lock`` and ``recorded_replace_lock`` see them. Skips the walk when the document
    has neither footnotes nor endnotes.
    """
    if doc.getFootnotes().getCount() == 0 and doc.getEndnotes().getCount() == 0:
        return []
    return [
        obj.name
        for obj in inventory_range_objects(doc, text_range, check_sections=False, recurse_tables=True)
        if obj.kind == "footnote"
    ]


def _section_lock_from_objects(
    objects: Sequence[RangeObject],
    *,
    replacing: bool,
    full_document: bool = False,
    check_enclosed_formatted_sections: bool = False,
) -> EditLock | None:
    """Turn the first blocking section or index hazard in *objects* into an ``EditLock``.

    When *replacing* is False (formatting, style changes, or non-replace inserts), enclosed
    index and linked sections are skipped: formatting across a linked section is not an edit
    lost on update, and ``ToxHeader``/``ToxContent`` sections are exempt in
    ``SwPaM::HasReadonlySel`` (``sw/source/core/crsr/pam.cxx:837``). When *replacing* is True,
    enclosed index, hidden, linked, and nested sections plus crossed section boundaries are
    all refused because replacing would delete, reveal, sever, or join across them. When
    *full_document* is True, ``section_boundary``/``nested_section`` are skipped (the entire
    body is being replaced) while ``formatted_section`` and ``enclosed_formatted_section``
    (columns or indents) are refused. When *check_enclosed_formatted_sections* is True on a
    non-``full_document`` replace (untracked ``selection``, ``search``, anchor replaces, and
    their ``dry_run`` rows), wholly enclosed sections with columns or indents are also refused
    so replacing cannot drop their layout.
    """
    for obj in objects:
        if obj.kind == "index":
            return EditLock("PROTECTED_SECTION", obj.name, (
                f"The edit falls inside the index {obj.name!r} (such as a table of contents), whose rows "
                "the next index update rebuilds from the headings; nothing was changed. Edit the "
                "heading itself, or change one row with index_refresh_toc_entry, "
                "index_insert_toc_entry or index_delete_toc_entry."))
        if replacing and obj.kind == "replace_index":
            return EditLock("DOCUMENT_INDEX", obj.name, (
                f"The edit spans or encloses the index {obj.name!r} (such as a table of contents), which "
                "replacing would delete or turn into plain text; nothing was changed. Edit text on one "
                "side of the index, or refresh entries with index_refresh_toc_entry or index_update_all."))
        if obj.kind == "protected_section":
            return EditLock("PROTECTED_SECTION", obj.name, (
                f"The edit touches or encloses the protected section {obj.name!r}; nothing was changed. "
                "Only if the user wants that text edited, unprotect it first with section_set_protection."))
        if replacing and obj.kind == "hidden_section":
            return EditLock("HIDDEN_SECTION", obj.name, (
                f"The edit touches or spans the hidden or conditional section {obj.name!r}, which replacing "
                "would delete or reveal; nothing was changed. Narrow the edit so it stays outside that "
                "section, or make it unconditionally visible first with section_set_visibility."))
        if obj.kind == "linked_section" or (replacing and obj.kind == "enclosed_linked_section"):
            return EditLock("LINKED_SECTION", obj.name, (
                f"The edit touches or encloses the section {obj.name!r}, which is linked to another source "
                "and is overwritten from it when the link updates; nothing was changed. Edit text outside "
                "it or tell the user to edit the source."))
        if replacing and not full_document and obj.kind in ("section_boundary", "nested_section"):
            if obj.kind == "nested_section":
                msg = (
                    f"The edit encloses the nested section {obj.name!r}, which replacing would delete; "
                    "nothing was changed. Edit text inside and outside the nested section separately."
                )
            else:
                msg = (
                    f"The edit crosses the boundary of section {obj.name!r}, which replacing would move "
                    "paragraphs into or out of; nothing was changed. Edit text inside and outside the "
                    "section separately."
                )
            return EditLock("SECTION_BOUNDARY", obj.name, msg)
        if full_document and obj.kind in ("formatted_section", "enclosed_formatted_section"):
            return EditLock("SECTION_BOUNDARY", obj.name, (
                f"The document contains section {obj.name!r} with columns or indents, which "
                "target='full_document' cannot rebuild; nothing was changed. Edit text inside or "
                "around the section with target='search' instead."
            ))
        if (
            replacing
            and not full_document
            and check_enclosed_formatted_sections
            and obj.kind == "enclosed_formatted_section"
        ):
            return EditLock("SECTION_BOUNDARY", obj.name, (
                f"The edit encloses section {obj.name!r} with columns or indents, which replacing "
                "would delete; nothing was changed. Edit text inside and outside the section separately."
            ))
    return None


def section_lock(
    doc: Any,
    text_range: Any,
    *,
    replacing: bool = False,
    check_enclosed_formatted_sections: bool = False,
) -> EditLock | None:
    """The lock when *text_range* touches, crosses, or encloses a guarded section or index, else None.

    UNO writes ignore section protection, so an edit there would change text the user locked,
    which Writer refuses by hand. Delegates to ``inventory_range_objects`` (section check only).
    Matches Writer's ``SwPaM::HasReadonlySel`` (``sw/source/core/crsr/pam.cxx:837``): always
    refuses when start or end lies in a protected section (including a protected index) or when
    a non-collapsed range encloses a protected non-index section, and always refuses a file- or
    DDE-linked section at start or end because it is overwritten from its source on update
    (``SwIntrnlSectRefLink::DataChanged``, ``sw/source/core/docnode/section.cxx``). When
    *replacing* is True, also refuses enclosed index, hidden/conditional, linked, and nested
    sections plus non-collapsed ranges that cross a plain section boundary (which Writer's
    ``SwContentNode::CanJoinNext`` would otherwise join across); pass
    *check_enclosed_formatted_sections=True* (untracked ``selection``, ``search``, anchor
    replaces, and their ``dry_run`` rows) to also refuse wholly enclosed sections with columns
    or indents. The enclosed check compares only sections in *text_range*'s own text, so a
    protected section inside a table cell or frame wholly inside a body selection is not
    caught here.
    """
    return _section_lock_from_objects(
        inventory_range_objects(doc, text_range, check_sections=True, check_portions=False),
        replacing=replacing,
        check_enclosed_formatted_sections=check_enclosed_formatted_sections,
    )


def blocking_section(rng: Any) -> Any | None:
    """The section an insert must go outside of to leave the index or protected section at *rng*.

    None when no index or protected section holds *rng* (a range, paragraph or table). Otherwise
    the outermost one that is an index, protected or linked: text beside an inner section but
    still inside a linked one is lost at the next link update. A section that is only linked
    gives None, so ``edit_lock`` still refuses the insert.
    """
    chain = sections_at(rng)
    blocking = [
        section
        for section in chain
        if section.getPropertyValue("DocumentIndex") is not None or section.getPropertyValue("IsProtected")
    ]
    if not blocking:
        return None
    return [section for section in chain if section in blocking or _is_linked(section)][-1]


def edge_blocking_section(doc: Any, target: str) -> Any | None:
    """``blocking_section`` for the start (``beginning``) or end (``end``) of the body, else None."""
    if doc.getTextSections().hasElements() is not True:
        return None
    text = doc.getText()
    if target == "end":
        return blocking_section(text.getEnd())
    if target == "beginning":
        # The first element, not getStart(): gotoStart steps past a leading table.
        return blocking_section(next(iter_elements(text.createEnumeration())))
    return None


def open_edge_paragraph(doc: Any, target: str) -> bool:
    """Open an empty paragraph for an insert at ``beginning`` or ``end``; True when one was added.

    One is needed before a leading table, and outside an index or protected section at either
    edge of the body, where an insert would otherwise land inside it. Nothing is added while
    changes are recorded. Call inside an undo step so rollback and Ctrl+Z remove the paragraph.
    """
    if record_changes.is_recording_changes(doc):
        return False
    section = edge_blocking_section(doc, target)
    if target == "beginning":
        return ensure_beginning_paragraph(doc, section)
    if section is None:
        return False
    # SwXText::insertTextContentAfter (sw/source/core/unocore/unotext.cxx) accepts only a
    # section or table as the neighbour, so pass the index's TextSection, not the index object.
    doc.getText().insertTextContentAfter(doc.createInstance("com.sun.star.text.Paragraph"), section)
    return True


_ANCHOR_ID_RE = re.compile(r'<a\b[^>]*?\s(?:id|name)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
# The XHTML read writes each footnote or endnote as a link id="body_ftnN" href="#ftnN"
# and its body as id="ftnN" href="#body_ftnN" (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl,
# concat('body_', @text:id) / concat('#body_', @text:id)); xmloff names both kinds ftn<N>
# (xmloff/source/text/txtftne.cxx). Import turns that markup (whether the attribute values are
# quoted or unquoted, as HTML allows) into body text and a plain link, so content carrying it
# cannot keep the note.
_NOTE_MARKER_RE = re.compile(r'\s(?:id|href)\s*=\s*["\']?#?(?:body_)?ftn\d+(?=["\'\s>/]|$)', re.IGNORECASE)


def _notes_deletable(content: str, delete_notes: bool) -> bool:
    """True when a replace with *content* may delete covered footnotes and endnotes.

    HTML content may drop a note unless it carries the read's note link markup
    (``_NOTE_MARKER_RE``), which import would turn into body text.
    """
    return delete_notes and not (content and _NOTE_MARKER_RE.search(html_lib.unescape(content)))


def _carried_anchor_ids(content: str) -> frozenset[str]:
    """Bookmark names carried as ``<a id="...">`` / ``<a name="...">`` in replacement HTML.

    ``_ANCHOR_ID_RE`` requires whitespace before ``id``/``name`` so ``data-id`` (which creates
    no bookmark) is excluded.
    """
    if not content or "<a" not in content.lower():
        return frozenset()
    return frozenset(html_lib.unescape(m.group(1)) for m in _ANCHOR_ID_RE.finditer(content))


def object_lock_message(
    subject: str,
    *,
    code: str,
    full_document: bool = False,
    has_footnote: bool = False,
    dropped_break: bool = False,
) -> str:
    """The refusal text for *subject*; *dropped_break* adds how to delete a paragraph without losing a break."""
    break_advice = (
        " If a paragraph you are deleting has the break, replace it together with the paragraph "
        "after it; if the paragraph you are keeping has it, replace the deleted one together with "
        "the paragraph before it. Send only the kept paragraph's text, as plain text."
        if dropped_break
        else ""
    )
    tail = (
        ", or edit the note with footnote_edit or delete it with footnote_delete; "
        "a search replace that does not cover the note anchor also works."
        if has_footnote
        else ", or ask the user to turn on Track Changes."
    )
    if code == "OBJECT_IN_ANCHOR_RANGE":
        return (
            f"The range from start_anchor through end_anchor contains {subject}; "
            "with Track Changes off, replacing the range would delete it. "
            f"Choose anchors that leave that object outside the range, use its dedicated tool{tail}"
            f"{break_advice}"
        )
    if full_document:
        return (
            f"Cannot replace the document with target='full_document' because it contains {subject}, "
            "which full_document would delete or corrupt; nothing was changed. Edit the surrounding "
            f"text with target='search', use the dedicated tool{tail}{break_advice}"
        )
    return (
        f"Cannot replace this range because it contains {subject}, which replacing would "
        "delete or corrupt; nothing was changed. Narrow the edit so it stays on one side "
        f"of that object, use the dedicated tool{tail}{break_advice}"
    )


def field_text_lock(doc: Any, found: Any, content: str, deletions: TrackedDeletions) -> EditLock | None:
    """Return the lock for HTML *content* that edits the text inside a field span carried from *found*, or None."""
    if not field_restore.carried_field_counts(content):
        return None
    # A read leaves out fields inside a tracked deletion, so only visible ones can stand for a span.
    rng = enumerable_range(found)
    fields = [
        portion.getPropertyValue("TextField")
        for para, state in iter_xtext_paragraphs(rng, deletions.state_at(rng))
        for portion, _text in visible_portions(para, state=state)
        if portion.getPropertyValue("TextPortionType") == "TextField"
    ]
    edited = field_restore.edited_field_text(doc, fields, content)
    if edited is None:
        return None
    live, carried = edited
    subject = f"field {live.title!r} (TextField)"
    return EditLock(
        "OBJECT_IN_REPLACE_RANGE",
        subject,
        f"The text {live.text!r} is inside {subject}. Writer generates that text, so it cannot be replaced "
        f"with {carried.text!r} as plain text; nothing was changed. Keep the field's span as it was read and "
        f"edit only the text around it.{field_restore.fixed_value_hint(live.title)} To write plain text in place of the field, send the text without the "
        "span, which needs Track Changes on.",
    )


def range_replace_lock(
    doc: Any,
    ranges: Sequence[Any],
    *,
    content: str = "",
    code: str = "OBJECT_IN_REPLACE_RANGE",
    check_sections: bool = True,
    recurse_tables: bool = False,
    include_paragraph_anchored: bool = False,
    check_table_formatting: bool = False,
    tables: Sequence[Any] = (),
    full_document: bool = False,
    replacing: bool = True,
    newlines_make_blocks: bool = False,
    expected_block_count: int | None = None,
    delete_notes: bool = False,
) -> EditLock | None:
    """Return an ``EditLock`` when replacing *ranges* with *content* would destroy a guarded object.

    Uses ``inventory_range_objects`` as the single inventory owner. Section and index locks are
    reported with their dedicated codes (``DOCUMENT_INDEX``, ``HIDDEN_SECTION``,
    ``PROTECTED_SECTION``, ``LINKED_SECTION``, ``SECTION_BOUNDARY``); inline objects, direct
    table breaks, direct paragraph breaks when *content* collapses paragraphs inline or
    *expected_block_count* disagrees with a range's element count, and (when
    ``check_table_formatting=True``) formatted tables that *content* does not carry back are
    refused with *code* naming every distinct object found. A carried CustomShape wrapper whose
    inner text changed is refused the same way, because import would rebuild it as a plain
    TextFrame. Tables in *tables* are checked whole for formatting, for callers whose ranges
    cover only those tables' cells. Fields and formulas
    are matched per instance because import recreates one object per carried span or formula;
    ruby stays a boolean because Writer reports both a start and an end ``Ruby`` portion per
    annotation. When *delete_notes* is True (for HTML replacement content; plain anchor and
    selection callers pass False because import cannot tell a kept note number from a dropped
    one), footnotes and endnotes are allowed to be deleted unless *content* carries read note
    link markup (``ftnN`` / ``body_ftnN`` in ``id``/``href``), which import would flatten into
    body text.
    """
    include_paragraph_breaks = _content_collapses_paragraphs(
        content, newlines_make_blocks=newlines_make_blocks,
    )
    objects: list[RangeObject] = []
    for rng in ranges:
        objects.extend(
            inventory_range_objects(
                doc,
                rng,
                check_sections=check_sections,
                check_portions=True,
                recurse_tables=recurse_tables,
                include_paragraph_anchored=include_paragraph_anchored,
                check_table_formatting=check_table_formatting,
                include_paragraph_breaks=include_paragraph_breaks,
                expected_block_count=expected_block_count,
            )
        )
    for tbl in tables:
        tbl_obj = _table_formatting_object(tbl)
        if tbl_obj is not None:
            objects.append(tbl_obj)
    edited_custom = image_placeholders.edited_carried_custom_shape_names(doc, content)
    if edited_custom:
        subject = ", ".join(
            f"drawing shape {name!r} (Frame)" for name in sorted(edited_custom)
        )
        return EditLock(
            code,
            subject,
            object_lock_message(subject, code=code, full_document=full_document),
        )
    if not objects:
        return None
    if check_sections:
        sec_lock = _section_lock_from_objects(
            objects,
            replacing=replacing,
            full_document=full_document,
        )
        if sec_lock is not None:
            return sec_lock
    carried_images = image_placeholders.carried_image_names(content, doc)
    carried_frames = image_placeholders.carried_frame_ids(content)
    carried_fields = field_restore.carried_field_counts(content)
    carried_bookmarks = _carried_anchor_ids(content)
    carried_range_bookmarks = (
        frozenset(r.name for r in html_import_prep.prepare_bookmarks_for_import(content, "").ranges)
        if content and "data-lo-bookmark-end" in content.lower()
        else frozenset()
    )
    carried_math = len(math_placeholders(content, "")[1]) if content else 0
    has_ruby = bool(content) and bool(html_ruby.ruby_placeholders(content, "")[1])
    drop_notes = _notes_deletable(content, delete_notes)
    blocked: list[RangeObject] = []
    for obj in objects:
        if obj.kind in _SECTION_LOCK_KINDS:
            continue
        if obj.kind == "footnote" and drop_notes:
            continue
        if obj.kind == "image" and obj.name and obj.name in carried_images:
            continue
        if obj.kind in ("frame", "shape") and image_placeholders.carries_frame_object(carried_frames, obj.name):
            continue
        if obj.kind == "field" and obj.name and carried_fields[obj.name] > 0:
            carried_fields[obj.name] -= 1
            continue
        # Point bookmarks survive via <a id="name"/>; range bookmarks survive when
        # <span data-lo-bookmark-end="name"/> is also carried.
        if obj.kind == "point_bookmark" and obj.name and obj.name in carried_bookmarks:
            continue
        if obj.kind == "bookmark" and obj.name and obj.name in carried_range_bookmarks:
            continue
        if obj.kind == "math" and carried_math > 0:
            carried_math -= 1
            continue
        if obj.kind == "ruby" and has_ruby:
            continue
        blocked.append(obj)
    if not blocked:
        return None
    labels = list(dict.fromkeys(obj.label for obj in blocked))
    subject = ", ".join(labels)
    has_footnote = any(obj.kind == "footnote" for obj in blocked)
    return EditLock(
        code,
        subject,
        object_lock_message(
            subject,
            code=code,
            full_document=full_document,
            has_footnote=has_footnote,
            dropped_break=any(obj.kind == "page_break" for obj in blocked),
        ),
    )


def recorded_replace_lock(
    doc: Any,
    ranges: Sequence[Any],
    *,
    content: str = "",
    full_document: bool = False,
    code: str = "OBJECT_IN_REPLACE_RANGE",
    delete_notes: bool = False,
    check_frames: bool,
) -> EditLock | None:
    """Refuse a recorded replace of a range holding a locked footnote/endnote or an uncarried inline/character-anchored frame.

    Notes refuse when the write cannot strike them cleanly: always for ``full_document`` and
    plain-text anchor or selection content (callers pass ``delete_notes=False``), and for HTML
    content that carries the read's note link markup; HTML content without that markup strikes
    the note as a tracked deletion, which Reject restores. Accepting a recorded replace over an
    ``AS_CHARACTER`` or ``AT_CHARACTER`` text frame that *content* does not carry deletes the
    frame. A carried CustomShape wrapper whose inner text changed is refused because import
    would rebuild it as a plain TextFrame. *code* is the error code to report
    (``OBJECT_IN_ANCHOR_RANGE`` for anchor ranges).
    *check_frames* is required so each caller explicitly opts in; a nameless frame
    (``obj.name == ""``) can never be carried and always fails closed when *check_frames* is True.
    """
    edited_custom = image_placeholders.edited_carried_custom_shape_names(doc, content)
    if edited_custom:
        subject = ", ".join(
            f"drawing shape {name!r} (Frame)" for name in sorted(edited_custom)
        )
        where = "the document with target='full_document'" if full_document else "this range"
        return EditLock(
            code,
            subject,
            f"Cannot replace {where} while changes are recorded because it contains {subject}, "
            "whose inner text the replacement would rebuild as a plain frame. Nothing was changed. "
            "Keep the text-box wrapper as it was read, or edit the box with shape_upsert.",
        )
    check_notes = not _notes_deletable(content, delete_notes)
    if not check_notes and not check_frames:
        return None
    objects = [
        obj
        for rng in ranges
        for obj in inventory_range_objects(doc, rng, check_sections=False, recurse_tables=True)
    ]
    if check_notes:
        note_labels = [obj.label for obj in objects if obj.kind == "footnote"]
        if note_labels:
            subject = ", ".join(dict.fromkeys(note_labels))
            where = "the document with target='full_document'" if full_document else "this range"
            message = (
                f"Cannot replace {where} while changes are recorded because it contains {subject}. "
                "The replacement cannot write footnotes or endnotes back, so accepting this change would "
                "delete each note (a copied note comes back as body text). Nothing was changed. "
                "Edit the text beside the note with target='search', change the note itself with footnote_edit, "
                "or delete it with footnote_delete."
            )
            return EditLock(code, subject, message)
    if not check_frames:
        return None
    carried_frames = image_placeholders.carried_frame_ids(content)
    frame_labels = [
        obj.label
        for obj in objects
        if obj.kind == "frame"
        and not image_placeholders.carries_frame_object(carried_frames, obj.name)
    ]
    if not frame_labels:
        return None
    subject = ", ".join(dict.fromkeys(frame_labels))
    where = "the document with target='full_document'" if full_document else "this range"
    message = (
        f"Cannot replace {where} while changes are recorded because it contains {subject}, "
        "which the replacement content does not carry. Accepting this change would delete each "
        "frame; nothing was changed. Narrow the edit so it stays beside the frame, include the "
        "frame wrapper from a full read, or edit the frame with frame tools."
    )
    return EditLock(code, subject, message)


def is_value_or_formula_cell(text_obj: Any) -> bool:
    """True when *text_obj* is a Writer table cell holding a numeric value or formula."""
    return uno_read(lambda: text_obj.getType().value, None) in ("VALUE", "FORMULA")


def guard_value_or_formula_cell(
    doc: Any,
    cell: Any,
    *,
    recording: bool,
    cell_label: str = "This cell",
) -> None:
    """Refuse tracked or object-destroying writes to a VALUE/FORMULA cell before any mutation.

    SwXCell::setString clears RES_BOXATR_VALUE and RES_BOXATR_FORMULA (sw_setString, unotbl.cxx),
    so rejecting a tracked change would not restore the formula/value, and an untracked whole-cell
    setString would delete any inline or anchored objects elsewhere in the cell.
    """
    if recording:
        raise ToolExecutionError(
            f"{cell_label} holds a formula or a number value. Writer cannot record replacing it as a "
            "tracked change: rejecting the change would bring back its text as plain text, not the "
            "formula or value, so the cell was not changed. Tell the user; they can edit the cell "
            "themselves.",
            code="CELL_VALUE_NOT_TRACKABLE",
        )
    if (obj_lock := range_replace_lock(doc, [cell], check_sections=False)) is not None:
        raise ToolExecutionError(obj_lock.message, code=obj_lock.code)


# Character styles that mark a footnote or endnote number. Word's "footnote reference" /
# "endnote reference" import as "Footnote Symbol" / "Endnote Symbol"
# (sw/source/writerfilter/dmapper/StyleSheetTable.cxx, ConvertStyleName), and LibreOffice's own
# .docx export writes rStyle FootnoteCharacters / EndnoteCharacters on the number run
# (sw/source/filter/ww8/docxattributeoutput.cxx, DocxAttributeOutput::FootnoteEndnoteRefTag),
# which reload as the user styles "Footnote Characters" / "Endnote Characters".
NOTE_NUMBER_CHAR_STYLES: frozenset[str] = frozenset(
    ("Footnote Symbol", "Footnote Characters", "Endnote Symbol", "Endnote Characters")
)


def _paragraph_styled_note_words(para: Any) -> list[tuple[Any, str]]:
    """Non-whitespace text portions in *para* carrying a note-number character style."""
    out: list[tuple[Any, str]] = []
    for portion in iter_elements(para.createEnumeration()):
        if portion.TextPortionType != "Text" or portion.getPropertyValue("CharStyleName") not in NOTE_NUMBER_CHAR_STYLES:
            continue
        text = portion.getString()
        if text.strip():
            out.append((portion, text))
    return out


def _styled_note_word_portions(note: Any) -> list[tuple[Any, str]]:
    """Non-whitespace text portions in *note*'s first paragraph carrying a note-number style.

    Inspects only paragraph 1 because Word's styled leading space (the space after the note
    number) sits there, so only paragraph 1 receives newly extended note-number styling.
    """
    para = next(iter_elements(note.createEnumeration()), None)
    if para is None or not supports_service(para, "com.sun.star.text.Paragraph"):
        return []
    return _paragraph_styled_note_words(para)


def has_styled_note_words(note: Any) -> bool:
    """True when any paragraph of *note* already has non-whitespace text in a note-number style.

    Scans the whole note rather than only paragraph 1 because an edit can merge a later
    paragraph's styled word into paragraph 1, where ``clear_note_number_style_on_words`` would
    then strip its style.
    """
    return any(
        _paragraph_styled_note_words(el)
        for el in iter_elements(note.createEnumeration())
        if supports_service(el, "com.sun.star.text.Paragraph")
    )


def clear_note_number_style_on_words(doc: Any, note: Any) -> None:
    """Drop the note-number character style from words in *note*'s first paragraph.

    Writer extends a character-style hint that ends where text is inserted (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx``), so words written right after Word's styled
    leading space would come out superscript. Callers must ensure no word already carried that
    style before the write (``footnote_edit`` via ``plain_text_blockers``; ``apply_content``
    checks ``has_styled_note_words`` over the whole note beforehand, so a word joined in from
    a later paragraph is never restyled), so any styled word comes from this edit. Recording
    is paused: the words sit inside the edit's own insertion, so clearing the style adds no
    separate Format change.
    """
    words: list[Any] = []
    for portion, text in _styled_note_word_portions(note):
        cur = note.createTextCursorByRange(portion.getStart())
        go_right(cur, len(text) - len(text.lstrip()), False)
        cur.gotoRange(portion.getEnd(), True)
        words.append(cur)
    if words:
        with record_changes.record_changes(doc, False):
            for cur in words:
                cur.setPropertyToDefault("CharStyleName")


def plain_text_blockers(
    doc: Any,
    text_obj: Any,
    *,
    check_paragraphs: bool = True,
    include_paragraph_anchored: bool = True,
    include_shown_form_fields: bool = True,
) -> list[str]:
    """Return human-readable labels for content in *text_obj* that is more than plain text.

    *include_paragraph_anchored* also lists AT_PARAGRAPH objects (default); pass False when the caller's write keeps them.
    *include_shown_form_fields* also lists checkboxes and drop-downs (``TextFieldStartEnd``) (default); pass False when the caller writes through ``record_preserve_replace``, which keeps a field the new text shows in place (``form_field_gaps``) and refuses text written at or over one with Track Changes off; while recording, text typed at a field goes in beside it and a whole rewrite strikes the field with the old text (Reject restores it).
    In a footnote or endnote, whitespace-only text before the first word that carries a note-number
    character style does not count: Word puts the space after the number in that style.
    """
    blockers: list[str] = [
        obj.label
        for obj in inventory_range_objects(
            doc,
            text_obj,
            check_sections=False,
            check_portions=True,
            include_paragraph_anchored=include_paragraph_anchored,
        )
        if include_shown_form_fields
        or not (obj.kind == "form_field" and obj.name in ZERO_RANGE_TEXT_PORTIONS)
    ]
    enum = uno_read(lambda: text_obj.createEnumeration(), None)
    if enum is None:
        return list(dict.fromkeys(blockers))
    para_count = 0
    # SwXFootnote reports com.sun.star.text.Footnote for footnotes and endnotes alike
    # (sw/source/core/unocore/unoftn.cxx, getSupportedServiceNames).
    in_note = supports_service(text_obj, "com.sun.star.text.Footnote")
    leading = True
    for elem in iter_elements(enum):
        if supports_service(elem, "com.sun.star.text.TextTable"):
            blockers.append("a nested table")
            continue
        para_count += 1
        if uno_read(lambda: bool(elem.getPropertyValue("NumberingIsNumber")), False):
            blockers.append("list numbering")
        p_enum = uno_read(lambda: elem.createEnumeration(), None)
        if p_enum is None:
            continue
        for portion in iter_elements(p_enum):
            ptype = uno_read(lambda: portion.TextPortionType, "Text")
            if ptype == "LineBreak":
                blockers.append("a line break")
            elif ptype == "Text":
                if uno_read(lambda: bool(portion.getPropertyValue("HyperLinkURL")), False):
                    blockers.append("a hyperlink")
                style = uno_read(lambda: portion.getPropertyValue("CharStyleName"), "")
                text = portion.getString()
                if style and not (in_note and leading and style in NOTE_NUMBER_CHAR_STYLES and text.isspace()):
                    blockers.append("a character style")
                if text.strip():
                    leading = False
    if check_paragraphs and para_count > 1:
        blockers.insert(0, "multiple paragraphs")
    return list(dict.fromkeys(blockers))


def pending_change_authors(model: Any, region: Any | None = None) -> list[str]:
    """Authors (first-seen order) of pending Insert/Delete redlines in *region* (a header, footer or
    note XText, with its tables and frames), or, when None, everywhere outside headers and footers."""
    redlines = model.getRedlines()
    authors: list[str] = []
    seen: set[str] = set()
    for rl in held_redlines(redlines):
        if rl.getPropertyValue("RedlineType") not in record_changes.INSERT_DELETE_REDLINES:
            continue
        text, _start, _end = redline_bounds(rl)
        if region is not None:
            if not uno_same(_host_text(text), region):
                continue
        elif in_header_footer(text):
            continue
        author = str(rl.getPropertyValue("RedlineAuthor") or "Unknown Author")
        if author not in seen:
            seen.add(author)
            authors.append(author)
    return authors


_FULL_DOCUMENT_ADVICE = (
    "Edit the text around them with target='search' (old_content, or start_anchor/end_anchor that do not span a tracked change). "
    "To replace the whole document, ask the user to turn on Track Changes or the record/wait review mode first, or to resolve those changes."
)


def raise_if_pending_changes_untracked(
    model: Any,
    region: Any | None = None,
    *,
    rewrite: str = "target='full_document'",
    advice: str = _FULL_DOCUMENT_ADVICE,
) -> None:
    """Refuse an unrecorded whole-text rewrite over pending Insert/Delete redlines.

    Without recording, clearing the text with ``setString("")`` removes every redline in that
    ``XText`` (``DocumentContentOperationsManager::DeleteRangeImplImpl``), whoever made it;
    writing back read text also silently accepts pending insertions. While recording,
    ``PreAppendDeleteRedline`` keeps another author's deletion and ``PreAppendForeignRedline``
    stacks the new deletion on another author's insertion, so nothing is lost. When *region* is
    None (``full_document``), header and footer redlines are untouched and do not count; when
    *region* is a header or footer ``XText``, only redlines hosted inside it count. Checks
    the live ``RecordChanges`` state, so record/wait mode (enabled by ``EditReviewSession.__enter__``)
    passes.
    """
    if record_changes.is_recording_changes(model):
        return
    authors = pending_change_authors(model, region)
    if authors:
        names = ", ".join(repr(a) for a in authors)
        subject = "Document" if region is None else "The text"
        raise ToolExecutionError(
            f"{subject} has pending tracked insertions or deletions (by {names}) and Track Changes is off, "
            f"so {rewrite} would remove them without review; nothing was changed. {advice}",
            code="PENDING_TRACKED_CHANGES",
        )



def range_paragraph_edges(text_range: Any) -> tuple[bool, bool]:
    """Return ``(at_para_start, at_para_end)`` for *text_range*."""
    text = text_range.getText()
    start = text.createTextCursorByRange(text_range.getStart())
    end = text.createTextCursorByRange(text_range.getEnd())
    return bool(start.isStartOfParagraph()), bool(end.isEndOfParagraph())


def _content_collapses_paragraphs(content: str, *, newlines_make_blocks: bool) -> bool:
    """True when *content* replaces a range inline and therefore joins covered paragraphs into one.

    Inline writes collapse every covered paragraph onto paragraph 0, so a direct break or page
    style on paragraph 2 or later can never survive and is refused pre-import by
    ``range_replace_lock``. Matches ``html_replace.replace_single_range_with_content``'s ``inline_preserve``
    when *newlines_make_blocks* is False (search/anchor paths) and ``content_is_block`` when
    *newlines_make_blocks* is True (selection/full_document paths), evaluated on raw *content*
    before image-placeholder swap and character-reference normalization (neither of which adds
    or removes block markup).
    """
    if not content:
        return True
    if html_import_styles.content_has_block_markup(content):
        return False
    if newlines_make_blocks:
        return not html_import_styles.content_is_block(content)
    return not (html_fragment_contains_mixed_math(content) and html_import_styles.content_is_block(content))
