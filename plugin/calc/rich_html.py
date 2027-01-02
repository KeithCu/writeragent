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
"""Import HTML into a Calc cell via a hidden Writer document, then a direct write or paste."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

import uno
import unohelper
from com.sun.star.datatransfer import XTransferable
from com.sun.star.table.CellHoriJustify import BLOCK, CENTER, RIGHT
from com.sun.star.util import NotNumericException

from plugin.doc.compound_undo import UndoStepOrRollback
from plugin.doc.text_helpers import (
    DeletionState,
    direct_para_values,
    is_text_table,
    iter_elements,
    iter_portions,
    iter_xtext_paragraphs,
)
from plugin.framework.errors import CalcError, ToolExecutionError, WriterAgentException, best_effort, reraise_if_disposed
from plugin.framework.i18n import _
from plugin.framework.scratch_writer import (
    clear_writer_body,
    is_scratch_document,
    load_scratch_document,
)
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import get_desktop, get_service_manager, supports_service, uno_same
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import EMPTY, FORMULA, TEXT, VALUE, PreserveCalcView, merged_areas
from plugin.calc.manipulator import (
    CellManipulator,
    check_editable,
    format_is_logical,
    range_has_locked_cell,
)
import plugin.writer.html_import as html_import
from plugin.writer.html_import_styles import normalize_character_references

log = logging.getLogger(__name__)

# Kept Writers are never closed, because closing after a paste can hang on Windows:
# close() can return and desktop.getComponents() then blocks while Calc holds the paste,
# so deferred close is not an option.
# They are reused via this list because a named frame target cannot find them:
# LoadEnv::impl_loadContent (framework/source/loadenv/loadenv.cxx) creates an unnamed frame.
# A list is used because SwHTMLParser::Show (sw/source/filter/html/swhtml.cxx) can
# dispatch events and start a nested paste. Main thread only.
# _GUARD_TEXT holds one character in the first paragraph that is never pasted; everything
# after it is deleted on reuse and joins into that clean guard paragraph, whereas
# setString("") keeps the first pasted paragraph's attributes.
_GUARD_TEXT = "x"
_PASTE_MARKER = "\ue000wa-paste\ue000"
_PARAGRAPH_BREAK = 0  # com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_LINE_BREAK = 1  # com.sun.star.text.ControlCharacter.LINE_BREAK
_TEXT_CONTENT_SERVICE = "com.sun.star.text.TextContent"
_TEXT_FRAME_SERVICE = "com.sun.star.text.TextFrame"
_RTF_MIME_TYPES = ("text/rtf", "text/richtext")
# RtfAttributeOutput::FontAlternateName (sw/source/filter/ww8/rtfattributeoutput.cxx)
# writes {\*\falt <alt>} in the font table; SvxRTFParser (editeng/source/rtf/svxrtf.cxx)
# appends ";<alt>" to the font family name, which .xlsx export writes verbatim.
_RTF_FALT_RE = re.compile(rb"\{\\\*\\falt [^{}]*\}")
# com.sun.star.style.ParagraphAdjust: 1=RIGHT, 2=BLOCK, 3=CENTER (the property is a short).
_PARA_ADJUST_TO_HORI_JUSTIFY = {1: RIGHT, 2: BLOCK, 3: CENTER}
# Subscript and superscript. Kept off _LOOK_PROPS so a cell-look restore does not
# flatten them; setPropertyValues wants the names in ascending order.
_ESC = ("CharEscapement", "CharEscapementHeight")
_idle_writers: list[Any] = []

# The character properties that make up a cell's look. Writer and Calc keep separate
# Western, Asian and complex-script font, size, posture and weight. Sorted, because
# XMultiPropertySet::setPropertyValues takes the names in ascending order.
_LOOK_PROPS = tuple(
    sorted(
        ["CharColor", "CharStrikeout", "CharUnderline"]
        + [
            name + script
            for name in ("CharFontName", "CharHeight", "CharPosture", "CharWeight")
            for script in ("", "Asian", "Complex")
        ]
    )
)
# A link keeps its own color and underline: Calc shows the link color anyway, but .xlsx
# export writes the stored one, and the cell's underline would replace the link's.
_LINK_PROPS = tuple(name for name in _LOOK_PROPS if name not in ("CharColor", "CharUnderline"))
# The attributes of the cell itself, not of its text, that the paste drops.
_CELL_PROPS = (
    "CellBackColor",
    "CellProtection",
    "HoriJustify",
    "VertJustify",
    "IsTextWrapped",
    "NumberFormat",
    "TopBorder2",
    "BottomBorder2",
    "LeftBorder2",
    "RightBorder2",
)


def _take_hidden_writer(uno_ctx: Any) -> Any:
    while _idle_writers:
        doc = _idle_writers.pop()
        if (
            is_scratch_document(doc)
            and clear_writer_body(doc, keep_chars=len(_GUARD_TEXT))
            and doc.getText().getString() == _GUARD_TEXT
        ):
            return doc
        log.debug("insert_cell_html_rich: dropping an unusable hidden Writer")
    desktop = get_desktop(uno_ctx)
    doc = (
        load_scratch_document(desktop, "private:factory/swriter", normal_view=True)
        if desktop is not None
        else None
    )
    if doc is None:
        raise ToolExecutionError("Could not create temporary Writer document")
    if not clear_writer_body(doc):
        # The paste needs select and getTransferable, which only a normal Writer view has
        # (SwPagePreview has neither). Closing a normal view clears Writer's active-view
        # pointer (sw/source/uibase/uiview/view.cxx ~SwViewGlueDocShell), which Manage Changes
        # dereferences (sw/source/uibase/misc/redlndlg.cxx SwRedlineAcceptDlg), so a Writer
        # that cannot be emptied stays open, hidden and registered as scratch.
        raise ToolExecutionError("Could not create temporary Writer document")
    doc.getText().setString(_GUARD_TEXT)
    return doc


def _look_of(props: Any) -> dict[str, Any]:
    """The look a cell or cell style holds."""
    return dict(zip(_LOOK_PROPS, props.getPropertyValues(_LOOK_PROPS)))


def _apply_cell_look(temp_doc: Any, look: dict[str, Any], other_cells_look: dict[str, Any]) -> None:
    """Give the imported text the cell's look wherever the HTML does not style it.

    Without this the paste carries the hidden Writer's look, which replaces the cell's.
    The HTML styles a property when it is a direct value on the run (<b>, <span style>) or
    on its paragraph (a style covering the whole paragraph is held there), or when it
    differs from the Standard paragraph style: <strong>, <em>, <code>, headings and link
    color come from named styles, which getPropertyStates does not report as direct.

    Only the first paragraph lands in the anchor cell: each later paragraph goes into a row
    below, and an HTML table into its own cells. Their text gets *other_cells_look*, because
    the anchor's look (a header's white bold, say) is not theirs.
    """
    standard = temp_doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard")
    defaults = standard.getPropertyValues(_LOOK_PROPS)
    paragraphs = iter_xtext_paragraphs(temp_doc.getText(), DeletionState())
    # The guard paragraph outlives this paste, so it must not take the cell's look.
    next(paragraphs, None)
    for index, (para, _state) in enumerate(paragraphs):
        wanted = look if index == 0 and para.getPropertyValue("TextTable") is None else other_cells_look
        para_states = para.getPropertyStates(_LOOK_PROPS)
        # A list, because writing attributes can split or merge the portions being walked.
        for portion in list(iter_elements(para.createEnumeration())):
            # One call each per portion: single reads and writes make large tables slow.
            columns = zip(
                _LOOK_PROPS,
                defaults,
                portion.getPropertyValues(_LOOK_PROPS),
                portion.getPropertyStates(_LOOK_PROPS),
                para_states,
            )
            unstyled = tuple(
                name
                for name, default, value, state, para_state in columns
                if value == default and "DIRECT_VALUE" not in (state.value, para_state.value)
            )
            if unstyled:
                portion.setPropertyValues(unstyled, tuple(wanted[name] for name in unstyled))


def _restore_cell_look(cell: Any, look: dict[str, Any], kept: dict[str, Any], doc: Any) -> None:
    """Put the cell's look and attributes back after the paste, keeping what the HTML styled.

    Pasting rich text drops the cell's direct attributes and leaves the styling in the
    text runs, so the cell would lose its fill (white text on a dark header becomes
    unreadable), number format, alignment, borders and protection, and the next write to the
    cell would start from the default. Calc's RTF import also drops a link's character
    attributes, so a link gets the look here, except its color and underline.

    *kept* holds the cell's direct values of _CELL_PROPS from before the paste.
    A kept BOOLEAN NumberFormat is not restored over a pasted number or formula:
    BOOLEAN would show the number as TRUE, and a pasted TRUE sets its own format.

    When the HTML styles the whole content, Calc holds that styling on the cell, so it is
    the cell's look from then on.
    """
    # What the paste set itself wins (a date's number format, or the HTML's alignment),
    # unless the cell's named style sets the same property: ScPatternAttr::SetStyleSheet
    # (sc/source/core/data/patattr.cxx) then clears the pasted value.
    # Only direct values are written, so a cell style's attributes do not become direct.
    pasted = direct_para_values(cell, _CELL_PROPS)
    pasted_type = cell.getType()
    formats = doc.getNumberFormats()
    for name, value in kept.items():
        if name not in pasted:
            # BOOLEAN shows every non-zero number as TRUE; a pasted TRUE sets
            # its own LOGICAL format, so the kept key is not put back.
            if name == "NumberFormat" and pasted_type in (VALUE, FORMULA) and format_is_logical(formats, int(value)):
                continue
            cell.setPropertyValue(name, value)
    # A number has no text runs: the paste put its styling on the cell itself.
    if cell.getType() not in (TEXT, EMPTY):
        return
    runs = []
    for para, _state in iter_xtext_paragraphs(cell.getText(), DeletionState()):
        for portion in iter_elements(para.createEnumeration()):
            if portion.getPropertyValue("TextPortionType") == "TextField":
                # All in one call: a field does not read back the attributes it holds, so
                # setting one property at a time undoes the ones set before. Before the
                # cell's attributes, or a cell holding only a link takes the link color.
                portion.setPropertyValues(_LINK_PROPS, tuple(look[name] for name in _LINK_PROPS))
            else:
                runs.append((portion, portion.getPropertyValues(_LOOK_PROPS)))
    # Setting the cell's attributes also makes Calc recalculate the row height.
    for name, value in look.items():
        cell.setPropertyValue(name, value)
    for portion, values in runs:
        portion.setPropertyValues(_LOOK_PROPS, values)


class _CleanRtfTransferable(unohelper.Base, XTransferable):  # type: ignore[misc, valid-type]
    """Expose only RTF flavors from *inner*, with ``\\falt`` alternate names removed.

    Dropping ``EMBED_SOURCE`` sends ``ScViewFunc::PasteFromTransferable``
    (``sc/source/ui/view/viewfun3.cxx``) straight to the RTF branch, and stripping
    ``{\\*\\falt ...}`` stops ``SvxRTFParser`` from appending ``;Arial`` to every pasted
    cell's font name.
    """

    def __init__(self, inner: Any) -> None:
        self._inner: Any = inner
        self._flavors: tuple[Any, ...] = tuple(
            f for f in inner.getTransferDataFlavors() if f.MimeType in _RTF_MIME_TYPES
        )

    def getTransferData(self, aFlavor: Any) -> Any:
        data = self._inner.getTransferData(aFlavor)
        if aFlavor.MimeType in _RTF_MIME_TYPES:
            return uno.ByteSequence(_RTF_FALT_RE.sub(b"", data.value))
        return data

    def getTransferDataFlavors(self) -> tuple[Any, ...]:
        return self._flavors

    def isDataFlavorSupported(self, aFlavor: Any) -> bool:
        return any(f.MimeType == aFlavor.MimeType for f in self._flavors)


def _table_frames(para: Any) -> list[list[Any]]:
    """Element lists of TextFrames anchored to *para* that contain a table.

    ``SwHTMLParser`` sets ``bForceFrame`` in ``SwHTMLParser::BuildTableCell``
    (``sw/source/filter/html/htmltab.cxx:3297``) for left- or right-aligned
    tables, wrapping them in a ``TextFrame`` so body and cell enumerations yield
    only the anchor paragraph.
    """
    anchored = list(iter_elements(para.createContentEnumeration(_TEXT_CONTENT_SERVICE)))
    for portion, kind in iter_portions(para.createEnumeration()):
        if kind == "Frame":
            anchored.extend(iter_elements(portion.createContentEnumeration(_TEXT_CONTENT_SERVICE)))
    frames: list[list[Any]] = []
    for obj in anchored:
        if not supports_service(obj, _TEXT_FRAME_SERVICE):
            continue
        els = list(iter_elements(obj.getText().createEnumeration()))
        if any(is_text_table(el) for el in els):
            frames.append(els)
    return frames


def _top_level_elements(temp_doc: Any) -> list[Any]:
    """Top-level paragraphs and tables in *temp_doc* after the guard paragraph."""
    elements = list(iter_elements(temp_doc.getText().createEnumeration()))[1:]
    # Strip trailing empty paragraphs (e.g. after <b>ok</b>) so the footprint does
    # not spill into a locked row below the anchor on a protected sheet. Keep one
    # that anchors a floating table.
    while (
        elements
        and not is_text_table(elements[-1])
        and not elements[-1].getString()
        and not _table_frames(elements[-1])
    ):
        elements.pop()
    return elements


def _table_column_edges(table: Any) -> set[int]:
    """Distinct cell-separator positions across every row of *table*.

    Calc builds one column per distinct right cell edge rather than the widest
    single row's cell count (``ScRTFParser::NewCellRow`` inserts each
    ``\\cellx`` into ``aColTwips`` and ``ScRTFParser::ColAdjust`` turns those
    edges into columns, ``sc/source/filter/rtf/rtfparse.cxx``).
    """
    edges: set[int] = set()
    row_set = table.getRows()
    # SwXTableColumns::getCount returns only the first row's box count
    # (sw/source/core/unocore/unotbl.cxx), so read every row's separators.
    for r_idx in range(int(row_set.getCount())):
        seps = row_set.getByIndex(r_idx).getPropertyValue("TableColumnSeparators")
        if seps:
            edges.update(int(sep.Position) for sep in seps)
    return edges


def _cells_frame_footprint(table: Any) -> tuple[int, int]:
    """``(cols, rows)`` added by floating tables anchored inside *table*'s cells."""
    cols = 1
    rows = 0
    for name in table.getCellNames():
        for cel in iter_elements(table.getCellByName(name).createEnumeration()):
            if is_text_table(cel):
                ft_cols, ft_rows = _cells_frame_footprint(cel)
                cols = max(cols, ft_cols)
                rows += ft_rows
                continue
            for frame_els in _table_frames(cel):
                ft_cols, ft_rows = _elements_footprint(frame_els)
                cols = max(cols, ft_cols)
                rows += ft_rows
    return cols, rows


def _cell_row_breaks(cell: Any) -> int:
    """Extra Calc rows that *cell* content occupies beyond its host table row.

    Every element except the last ends a row; a nested table adds its own rows.
    ``ScRTFParser::ProcToken`` (`sc/source/filter/rtf/rtfparse.cxx`), ``RTF_PAR``
    case, starts a new row only while ``pActDefault`` is null. ``RTF_INTBL``
    calls ``NewCellRow``, which sets ``pActDefault``, unless the last token was
    ``\\intbl``, ``\\cell`` or ``\\par``.
    """
    elements = list(iter_elements(cell.createEnumeration()))
    return sum(_nested_table_rows(el) if is_text_table(el) else 1 for el in elements[:-1])


def _nested_table_rows(table: Any) -> int:
    """Calc rows a nested *table* occupies, including extra rows inside its cells."""
    return int(table.getRows().getCount()) + sum(
        _cell_row_breaks(table.getCellByName(name)) for name in table.getCellNames()
    )


def _needs_trailing_break(elements: list[Any]) -> bool:
    """True when a paste selection would hold only empty anchor paragraphs.

    Writer treats a selection from an empty anchor paragraph to the start of
    the following empty paragraph as a Backspace/Delete range and omits the
    frame from the copy (``IsNotBackspaceHeuristic``,
    ``sw/source/core/undo/undobj.cxx:1676``; called by
    ``IsSelectFrameAnchoredAtPara``, ``undobj.cxx:1731``, from
    ``DocumentContentOperationsManager::CopyFlyInFlyImpl``,
    ``sw/source/core/doc/DocumentContentOperationsManager.cxx:4101``).
    """
    return bool(elements) and all(not is_text_table(el) and not el.getString() for el in elements)


def _elements_footprint(elements: list[Any], *, top_level: bool = False) -> tuple[int, int]:
    """Estimate ``(cols, rows)`` occupied by *elements* (top-level body or inside a frame)."""
    cols = 1
    rows = 0
    run_edges: set[int] = set()
    run_width: Any = None
    for index, el in enumerate(elements):
        if is_text_table(el):
            # Writer RTF starts a leading top-level table one row below the anchor.
            if top_level and index == 0:
                rows += 1
            rows += int(el.getRows().getCount())
            table_width = el.getPropertyValue("Width")
            edges = _table_column_edges(el)
            # Back-to-back tables with the same width share aColTwips until a
            # paragraph ends the run (ScRTFParser::ColAdjust, rtfparse.cxx).
            run_edges = run_edges | edges if run_width is not None and table_width == run_width else edges
            run_width = table_width
            cols = max(cols, len(run_edges) + 1)
            first_cell = el.getCellByName(el.getCellNames()[0])
            first_els = list(iter_elements(first_cell.createEnumeration()))
            prev_is_table = index > 0 and is_text_table(elements[index - 1])
            # Inline nested rows expand only from the first cell, and only when
            # that cell starts with a table and this table does not follow another.
            if first_els and is_text_table(first_els[0]) and not prev_is_table:
                rows += _cell_row_breaks(first_cell)
            ft_cols, ft_rows = _cells_frame_footprint(el)
            cols = max(cols, ft_cols)
            rows += ft_rows
        else:
            run_width = None
            for frame_els in _table_frames(el):
                ft_cols, ft_rows = _elements_footprint(frame_els)
                cols = max(cols, ft_cols)
                rows += ft_rows
            rows += 1
    return cols, rows


def _paste_footprint(elements: list[Any]) -> tuple[int, int]:
    """Estimate ``(cols, rows)`` that pasting *elements* into Calc touches.

    The estimate drives the array-formula check, the locked-cell check, the
    unmerge range, and where OCR output is placed so an under-count cannot
    overwrite nearby cells. A nested table expands into extra rows when it is
    the first content of the outer table's first cell and the previous top-level
    element is not a table. Floating tables inside ``TextFrame``s are emitted as
    standalone RTF tables wherever they are anchored, so every element in the
    frame counts (without a leading-table blank row).
    """
    cols, rows = _elements_footprint(elements, top_level=True)
    if _needs_trailing_break(elements):
        rows += 1
    return cols, max(1, rows)


def _unmerge_ranges(sheet: Any, merged: list[tuple[int, int, int, int]]) -> None:
    """Unmerge *merged* before pasting so RTF2Doc cannot leave stale ScMF::Hor/Ver flags.

    RTF2Doc clears the anchor's ``ScMergeAttr`` while leaving overlapped flags on the
    other cells, after which ``ScDocFunc::UnmergeCells`` skips the range and
    ``ScDocFunc::MergeCells`` (``sc/source/ui/docshell/docfunc.cxx``) silently refuses
    to re-merge it.
    """
    for c1, r1, c2, r2 in merged:
        sheet.getCellRangeByPosition(c1, r1, c2, r2).merge(False)


def _restore_merged_ranges(sheet: Any, merged: list[tuple[int, int, int, int]]) -> None:
    """Re-merge ranges unmerged for the paste when nothing outside the anchor holds content.

    Skips ranges overlapped by a new merge, or where the paste wrote into a covered cell
    (leaving them unmerged keeps that content visible).
    """
    for c1, r1, c2, r2 in merged:
        merged_range = sheet.getCellRangeByPosition(c1, r1, c2, r2)
        if merged_range.getIsMerged():
            continue
        # CellFlags: VALUE (1) | DATETIME (2) | STRING (4) | FORMULA (16) = 23.
        content_addrs = merged_range.queryContentCells(23).getRangeAddresses()
        if any(
            (ca.StartColumn, ca.StartRow, ca.EndColumn, ca.EndRow) != (c1, r1, c1, r1)
            for ca in content_addrs
        ):
            continue
        check = sheet.createCursorByRange(merged_range)
        check.collapseToMergedArea()
        addr = check.getRangeAddress()
        if (addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow) == (c1, r1, c2, r2):
            merged_range.merge(True)


def _is_covered_merge_cell(sheet: Any, col: int, row: int) -> bool:
    """True when *(col, row)* sits inside a merge and is not that merge's first cell."""
    cursor = sheet.createCursorByRange(sheet.getCellByPosition(col, row))
    cursor.collapseToMergedArea()
    addr = cursor.getRangeAddress()
    return (int(addr.StartColumn), int(addr.StartRow)) != (col, row)


def _covers_merge_cell(sheet: Any, addr: Any, count: int) -> bool:
    """True when any cell in the vertical strip starting at *addr* is a covered merge cell."""
    return any(
        _is_covered_merge_cell(sheet, int(addr.Column), int(addr.Row) + offset)
        for offset in range(count)
    )


def _direct_write_allowed(
    sheet: Any, addr: Any, direct_elements: list[Any], is_protected: bool
) -> bool:
    """True when paragraph HTML can be written without the paste.

    On a protected sheet every target cell must be unlocked; ``=`` text stays
    on the direct path and is stored as text, and the caller refuses covered
    merge cells instead of writing hidden text into them. On an unprotected
    sheet a covered merge cell or a paragraph that starts with ``=`` uses the
    paste, which unmerges first and keeps the paste's formula and link-formula
    check. A formula sent through the paste still loses the dropdown, comment
    and conditional format.
    """
    if is_protected:
        return not range_has_locked_cell(
            sheet.getCellRangeByPosition(
                addr.Column, addr.Row, addr.Column, addr.Row + len(direct_elements) - 1
            )
        )
    if any(el.getString().startswith("=") for el in direct_elements):
        return False
    # A covered merge cell would hide a direct write; paste unmerges first.
    return not _covers_merge_cell(sheet, addr, len(direct_elements))


def _apply_detected_format(doc: Any, uno_ctx: Any, cell: Any, text: str) -> None:
    """Give a FormulaLocal write the format NumberFormatter detects, except a plain number.

    ``ScColumn::SetString`` (``sc/source/core/data/column3.cxx``) keeps a number
    format such as ``#,##0.00``, so ``2024-03-04``, ``50%``, ``$5.00`` and
    ``1e5`` would otherwise keep that format. A date cell keeps its own date
    format (``DD.MM.YYYY`` stays ``DD.MM.YYYY``). A plain number still keeps
    the cell's format.
    """
    if cell.getType() != VALUE:
        return
    smgr: Any = get_service_manager(uno_ctx)
    formatter = smgr.createInstanceWithContext("com.sun.star.util.NumberFormatter", uno_ctx)
    formatter.attachNumberFormatsSupplier(unwrap_uno(doc))
    try:
        key = int(formatter.detectNumberFormat(int(cell.getPropertyValue("NumberFormat")), text))
    except NotNumericException:
        return
    # NUMBER=16 (offapi/com/sun/star/util/NumberFormat.idl). Percent, currency,
    # scientific, date and time are other types and take the detected key.
    if int(doc.getNumberFormats().getByKey(key).Type) != 16:
        cell.setPropertyValue("NumberFormat", key)


def _apply_link_look(cell: Any, portions: list[Any]) -> None:
    """Copy each Writer link's look onto the matching Calc URL field.

    A field inserted through ``XText`` keeps the cell's character color and has
    no underline. The field object has no ``CharColor``; the look is set on the
    cell portion, in one ``setPropertyValues`` call because a field does not
    read back what it holds. The field also takes the link's subscript or
    superscript; without that write it would keep the escapement of the text
    it replaced.
    """
    names = tuple(sorted(_LOOK_PROPS + _ESC))
    link_looks = [
        tuple(portion.getPropertyValues(names))
        for portion in portions
        if portion.getPropertyValue("HyperLinkURL")
    ]
    if not link_looks:
        return
    fields = [
        portion
        for para, _state in iter_xtext_paragraphs(cell.getText(), DeletionState())
        for portion in iter_elements(para.createEnumeration())
        if portion.getPropertyValue("TextPortionType") == "TextField"
    ]
    for field, values in zip(fields, link_looks):
        field.setPropertyValues(names, values)


def _write_paragraph_into_cell(
    doc: Any, uno_ctx: Any, cell: Any, para: Any, wanted: dict[str, Any]
) -> None:
    """Write one Writer paragraph into *cell* without pasting.

    ``ScImportExport::RTF2Doc`` (``sc/source/ui/docshell/impex.cxx``) clears
    ``ATTRIB`` and notes, and on a protected sheet replaces the pattern with a
    default locked one. ``ScStyleObj`` checks ``lcl_AnyTabProtected``
    (``sc/source/ui/unoobj/styleuno.cxx:424``), which rules out keeping the cell
    unlocked with a temporary cell style while any sheet is protected.
    """
    # Do not clear the cell first: a blanking setString plus a later write makes
    # Undo drop the comment. FormulaLocal replaces the content. The XText path
    # selects the old text and replaces it on the first write; later writes land
    # on a collapsed cursor, so replace is the same as insert.
    adjust = para.getPropertyValue("ParaAdjust")
    if adjust in _PARA_ADJUST_TO_HORI_JUSTIFY:
        cell.setPropertyValue("HoriJustify", _PARA_ADJUST_TO_HORI_JUSTIFY[adjust])
    portions = list(iter_elements(para.createEnumeration()))
    if (
        len(portions) == 1
        and portions[0].getPropertyValue("TextPortionType") == "Text"
        and not portions[0].getPropertyValue("HyperLinkURL")
        and portions[0].getPropertyValue("CharEscapement") == 0
    ):
        raw_text = portions[0].getString()
        # Keep "=" and "'" on the XText branch: FormulaLocal has no link-formula check
        # (unlike ScEEImport::WriteToDocument's mbCheckLinkFormula = true) and strips a
        # leading apostrophe (eeimpars.cxx:340 sets mbHandleApostrophe = false).
        if "\n" not in raw_text and not raw_text.startswith(("=", "'")):
            values = portions[0].getPropertyValues(_LOOK_PROPS)
            # Compare with the target cell now: a later paragraph's wanted look is
            # Default, while the cell may still hold its old look.
            if dict(zip(_LOOK_PROPS, values)) != _look_of(cell):
                cell.setPropertyValues(_LOOK_PROPS, values)
            cell.setPropertyValue("FormulaLocal", raw_text)
            _apply_detected_format(doc, uno_ctx, cell, raw_text)
            return
    # Each insertString stores the cell. While the stored text is still a number
    # such as "5", ScDocFunc::SetStringCell (sc/source/ui/docshell/docfunc.cxx)
    # calls ScColumn::ParseString (sc/source/core/data/column3.cxx) with
    # setTextInput(), which applies the Text format without an undo action.
    # Setting NumberFormat first and putting the old format back afterwards
    # records both changes, so Undo restores the prior format.
    kept_format = direct_para_values(cell, ("NumberFormat",))
    cell.setPropertyValue("NumberFormat", CellManipulator(CalcBridge(doc)).number_format_key("@"))
    cell_text = cell.getText()
    cursor = cell_text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    for portion in portions:
        url = portion.getPropertyValue("HyperLinkURL")
        if url:
            field = doc.createInstance("com.sun.star.text.textfield.URL")
            field.setPropertyValue("URL", url)
            field.setPropertyValue("Representation", portion.getString())
            cell_text.insertTextContent(cursor, field, True)
            cursor.gotoEnd(False)
            continue
        values = portion.getPropertyValues(_LOOK_PROPS)
        segments = portion.getString().split("\n")
        for seg_idx, seg in enumerate(segments):
            if seg_idx > 0:
                cell_text.insertControlCharacter(cursor, _LINE_BREAK, True)
                cursor.gotoEnd(False)
            if not seg:
                continue
            cell_text.insertString(cursor, seg, True)
            cursor.gotoEnd(False)
            # XTextCursor counts UTF-16 code units, not Python code points.
            cursor.goLeft(len(seg.encode("utf-16-le")) // 2, True)
            cursor.setPropertyValues(_LOOK_PROPS, values)
            cursor.setPropertyValues(_ESC, portion.getPropertyValues(_ESC))
            cursor.gotoEnd(False)
    # An empty paragraph writes nothing, so the selected old text is still there.
    if cursor.getString():
        cursor.setString("")
    _apply_link_look(cell, portions)
    if kept_format:
        cell.setPropertyValue("NumberFormat", kept_format["NumberFormat"])
    else:
        cell.setPropertyToDefault("NumberFormat")
    # After the link look: a cell holding only a link would otherwise take the
    # link's color and underline as its own. This also puts whole-text bold,
    # color or size back when Calc stored that styling on the cell.
    _restore_cell_look(cell, wanted, {}, doc)


def _release_clipboard_if_holds(uno_ctx: Any, transferable: Any) -> None:
    """If SystemClipboard still owns *transferable*, replace it after the paste.

    SwXTextView.getTransferable() builds a SwTransferable bound to that Writer
    shell (PrepareForCopy). The clipboard must not keep this Writer's
    SwTransferable as owner after the paste (on Windows the OLE clipboard can
    retain that owner after insertTransferable). Touch the clipboard only when
    it holds this object so a user copy is left alone.
    """
    def _release() -> None:
        # Do not import chatbot for the clipboard; LibrePy ships this module.
        smgr: Any = get_service_manager(uno_ctx)
        clip = smgr.createInstanceWithContext("com.sun.star.datatransfer.clipboard.SystemClipboard", uno_ctx)
        contents = clip.getContents()
        if contents is not None and uno_same(contents, transferable):
            # None, None drops the previous owner (lostOwnership) without a new OLE source.
            clip.setContents(None, None)

    best_effort(_release, "release clipboard after rich HTML paste")


def _insert_html_rich(
    doc: Any,
    uno_ctx: Any,
    html: str,
    resolve_anchor: Callable[[int], str],
) -> str:
    """Import *html* into a hidden Writer, resolve the anchor from its column width, and insert it."""
    if not (html or "").strip():
        raise ToolExecutionError("HTML content is empty")

    content = normalize_character_references(html)
    prepared = html_import.ensure_html_linebreaks(content)

    step = "start"
    temp_doc = None
    transferable: Any = None
    try:
        step = "load hidden Writer"
        temp_doc = _take_hidden_writer(uno_ctx)

        text = temp_doc.getText()
        cursor = text.createTextCursor()
        cursor.gotoEnd(False)
        text.insertControlCharacter(cursor, _PARAGRAPH_BREAK, False)
        step = "insert HTML into hidden Writer"
        html_import.insert_html_fragment_at_cursor(cursor, prepared, wrap=False, advance=True)
        step = "measure paste footprint"
        elements = _top_level_elements(temp_doc)
        cols, rows = _paste_footprint(elements)
        step = "resolve anchor"
        # Cell addresses use the bridge so sheet prefixes resolve (same as other cell tools).
        cell = CalcBridge(doc).get_cell_by_address(resolve_anchor(cols).strip())
        # Check the anchor before editing; protected sheets also check the paste footprint below.
        check_editable(doc, cell_range=cell)
        replaced = cell.getFormula() if cell.getType() == FORMULA else cell.getString()
        look = _look_of(cell)
        kept = direct_para_values(cell, _CELL_PROPS)
        other_cells_look = _look_of(doc.getStyleFamilies().getByName("CellStyles").getByName("Default"))
        step = "apply cell look"
        _apply_cell_look(temp_doc, look, other_cells_look)
        sheet = cell.getSpreadsheet()
        addr = cell.getCellAddress()
        max_col = int(sheet.getColumns().getCount()) - 1
        max_row = int(sheet.getRows().getCount()) - 1
        is_protected = sheet.isProtected()
        direct_elements = elements[: max_row - addr.Row + 1]
        arrays = CellManipulator(CalcBridge(doc))
        if (
            direct_elements
            and all(not is_text_table(el) and not _table_frames(el) for el in direct_elements)
            and _direct_write_allowed(sheet, addr, direct_elements, is_protected)
        ):
            if is_protected and _covers_merge_cell(sheet, addr, len(direct_elements)):
                raise CalcError(
                    f"Cannot write into a covered merged cell on protected sheet '{sheet.getName()}'. "
                    "Target the merge's top-left cell instead.",
                    code="INVALID_PARAM",
                )
            # A one-cell write replaces that cell, including a one-cell array.
            # A taller paste still refuses an array that sits entirely inside the
            # filled rows, because only one cell was meant as the target.
            arrays.raise_if_intersects_array(
                sheet,
                int(addr.Column),
                int(addr.Row),
                int(addr.Column),
                int(addr.Row) + len(direct_elements) - 1,
                allow_contained=len(direct_elements) == 1,
            )
            step = "write paragraph cells"
            with UndoStepOrRollback(doc, _("WriterAgent: Insert HTML")):
                for row_offset, para in enumerate(direct_elements):
                    target_cell = cell if row_offset == 0 else sheet.getCellByPosition(addr.Column, addr.Row + row_offset)
                    wanted = look if row_offset == 0 else other_cells_look
                    _write_paragraph_into_cell(doc, uno_ctx, target_cell, para, wanted)
            return replaced
        end_col = min(addr.Column + cols - 1, max_col)
        end_row = min(addr.Row + rows - 1, max_row)
        # Refuse before clearing the anchor or calling insertTransferable.
        # An intersecting array formula would be cut; a one-cell paste may
        # replace a one-cell array, while a larger footprint still refuses an
        # array that sits entirely inside it because only one cell is meant.
        arrays.raise_if_intersects_array(
            sheet,
            int(addr.Column),
            int(addr.Row),
            int(end_col),
            int(end_row),
            allow_contained=(cols, rows) == (1, 1),
        )
        # ScImportExport::StartPaste (sc/source/ui/docshell/impex.cxx:230) rejects
        # any range containing a locked cell with a dialog and returns false, which
        # ScTabViewObj::insertTransferable discards, so locked cells are refused here.
        if is_protected:
            check_editable(
                doc,
                cell_range=sheet.getCellRangeByPosition(addr.Column, addr.Row, end_col, end_row),
            )
        step = "find merged ranges"
        # Do not unmerge on a protected sheet: ScDocFunc::UnmergeCells has no protection
        # test (sc/source/ui/docshell/docfunc.cxx), so it would unmerge locked cells whose
        # paste and re-merge are then refused; when the paste does run on a protected sheet
        # it locks the cells it writes, so the re-merge would be refused anyway.
        merged = [] if is_protected else list(merged_areas(sheet, addr.Column, addr.Row, end_col, end_row))

        if _needs_trailing_break(elements):
            end = text.createTextCursor()
            end.gotoEnd(False)
            text.insertControlCharacter(end, _PARAGRAPH_BREAK, False)
        # Hidden Writer docs must not use getViewCursor() — it can crash the
        # process (no real view). Select after the guard paragraph with a text
        # cursor and XSelectionSupplier.select, then getTransferable().
        w_ctrl = temp_doc.getCurrentController()
        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.goRight(len(_GUARD_TEXT) + 1, False)
        sel.gotoEnd(True)
        w_ctrl.select(sel)
        step = "get transferable"
        # A normal Writer view (SwXTextView) is an XTransferableSupplier.
        transferable = w_ctrl.getTransferable()
        # Do not read SystemClipboard before the paste. getContents() attaches
        # the Windows OLE clipboard thread and a later desktop enum can block.
        # Release-if-ours below is the only clipboard touch.

        # Group the marker write and the paste into one Ctrl+Z step; if the paste
        # raises or is silently refused, UndoStepOrRollback rolls back so the cell
        # keeps its previous content and attributes. Restore the user's active sheet
        # and selection afterwards because insertTransferable requires selecting the
        # target cell first.
        with PreserveCalcView(doc):
            with UndoStepOrRollback(doc, _("WriterAgent: Insert HTML")):
                if merged:
                    step = "unmerge ranges"
                    _unmerge_ranges(sheet, merged)
                before = cell.getFormula()
                # insertTransferable returns nothing, and a paste that runs always
                # replaces the anchor; write a marker so a silent refusal is detected.
                cell.getText().setString(_PASTE_MARKER)

                c_ctrl = doc.getCurrentController()
                step = "select cell"
                c_ctrl.select(cell)
                step = "insert transferable"
                # The Calc view (ScTabViewObj) is an XTransferableSupplier.
                c_ctrl.insertTransferable(_CleanRtfTransferable(transferable))
                if cell.getString() == _PASTE_MARKER:
                    # Restore explicitly so the marker cannot remain when undo is locked.
                    cell.setFormula(before)
                    if is_protected:
                        name = sheet.getName()
                        raise CalcError(
                            f"Sheet '{name}' is protected; the HTML fills more cells than the estimated range "
                            "and some of them are locked. Ask the user before unprotecting it with sheet_protect.",
                            code="CELLS_PROTECTED",
                        )
                    raise ToolExecutionError(
                        "LibreOffice refused the paste (for example, it would change part of an array formula)."
                    )
                step = "restore cell look"
                # Only the anchor cell: the paste does not report which other cells got text.
                _restore_cell_look(cell, look, kept, doc)
                if merged:
                    step = "restore merged ranges"
                    _restore_merged_ranges(sheet, merged)
    except WriterAgentException:
        raise
    except Exception as e:
        reraise_if_disposed(e)
        log.debug("insert_cell_html_rich failed", exc_info=True)
        raise ToolExecutionError(f"Failed to insert HTML into cell at {step!r}: {e}") from e
    finally:
        if transferable is not None:
            _release_clipboard_if_holds(uno_ctx, transferable)
        if temp_doc is not None:
            _idle_writers.append(temp_doc)
    return replaced


def insert_cell_html_rich(doc: Any, uno_ctx: Any, cell_address: str, html: str) -> str:
    """Replace one cell's content with rich text parsed from *html*.

    *cell_address* may include a sheet prefix (resolved via CalcBridge).

    *uno_ctx* is the UNO component context (e.g. ``ToolContext.ctx``).

    Imports HTML using the same StarWriter HTML filter as Writer, then writes
    paragraphs into the target cells or pastes a table. Images and embedded
    objects are not supported.

    Returns the cell's prior content (formula text when it held a formula,
    otherwise its display string; ``""`` when empty).
    """
    return _insert_html_rich(doc, uno_ctx, html, lambda _cols: cell_address)


def insert_html_at_measured_anchor(
    doc: Any, uno_ctx: Any, html: str, resolve_anchor: Callable[[int], str]
) -> str:
    """Import *html*, pass its measured column width to *resolve_anchor*, and insert at the returned cell."""
    return _insert_html_rich(doc, uno_ctx, html, resolve_anchor)
