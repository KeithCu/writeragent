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
"""Import HTML into a Calc cell via a hidden Writer document and transferable paste."""

from __future__ import annotations

import logging
from typing import Any

from plugin.doc.compound_undo import UndoStepOrRollback
from plugin.doc.text_helpers import DeletionState, direct_para_values, iter_elements, iter_xtext_paragraphs
from plugin.framework.errors import ToolExecutionError, best_effort, reraise_if_disposed
from plugin.framework.i18n import _
from plugin.framework.scratch_writer import (
    clear_writer_body,
    is_scratch_document,
    load_scratch_document,
)
from plugin.framework.uno_context import get_desktop, get_service_manager, uno_same
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import EMPTY, FORMULA, TEXT, PreserveCalcView
from plugin.calc.manipulator import check_editable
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
_PARAGRAPH_BREAK = 0  # com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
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
_FONT_PROPS = tuple(name for name in _LOOK_PROPS if name.startswith("CharFontName"))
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


def _cell_font_name(name: str, value: Any, look: dict[str, Any]) -> Any:
    """*value*, or the cell's own spelling when it is the cell's font with fallbacks added.

    The paste turns "Liberation Sans" into "Liberation Sans;Arial", which .xlsx export
    writes as the name of a font that does not exist.
    """
    if name in _FONT_PROPS and value.split(";")[0] == look[name].split(";")[0]:
        return look[name]
    return value


def _restore_cell_look(cell: Any, look: dict[str, Any], kept: dict[str, Any]) -> None:
    """Put the cell's look and attributes back after the paste, keeping what the HTML styled.

    Pasting rich text drops the cell's direct attributes and leaves the styling in the
    text runs, so the cell would lose its fill (white text on a dark header becomes
    unreadable), number format, alignment, borders and protection, and the next write to the
    cell would start from the default. Calc's RTF import also drops a link's character
    attributes, so a link gets the look here, except its color and underline.

    *kept* holds the cell's direct values of _CELL_PROPS from before the paste.

    On a protected sheet the paste locks the cell, and ScDocFunc::ApplyAttributes
    (sc/source/ui/docshell/docfunc.cxx) then ignores the cell-level writes without an error.

    When the HTML styles the whole content, Calc holds that styling on the cell, so it is
    the cell's look from then on.
    """
    # What the paste set itself wins (a date's number format, or the HTML's alignment),
    # unless the cell's named style sets the same property: ScPatternAttr::SetStyleSheet
    # (sc/source/core/data/patattr.cxx) then clears the pasted value.
    # Only direct values are written, so a cell style's attributes do not become direct.
    pasted = direct_para_values(cell, _CELL_PROPS)
    for name, value in kept.items():
        if name not in pasted:
            cell.setPropertyValue(name, value)
    # A number has no text runs: the paste put its styling on the cell itself.
    if cell.getType() not in (TEXT, EMPTY):
        for name in _FONT_PROPS:
            value = cell.getPropertyValue(name)
            font = _cell_font_name(name, value, look)
            if font != value:
                cell.setPropertyValue(name, font)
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
                values = portion.getPropertyValues(_LOOK_PROPS)
                runs.append((portion, tuple(_cell_font_name(n, v, look) for n, v in zip(_LOOK_PROPS, values))))
    # Setting the cell's attributes also makes Calc recalculate the row height.
    for name, value in look.items():
        cell.setPropertyValue(name, value)
    for portion, values in runs:
        portion.setPropertyValues(_LOOK_PROPS, values)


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


def insert_cell_html_rich(doc: Any, uno_ctx: Any, cell_address: str, html: str) -> str:
    """Replace one cell's content with rich text parsed from *html*.

    *cell_address* may include a sheet prefix (resolved via CalcBridge).

    *uno_ctx* is the UNO component context (e.g. ``ToolContext.ctx``).

    Imports HTML using the same StarWriter HTML filter as Writer, then pastes
    into the target cell. Images and embedded objects are not supported.

    Returns the cell's prior content (formula text when it held a formula,
    otherwise its display string; ``""`` when empty).
    """
    if not (html or "").strip():
        raise ToolExecutionError("HTML content is empty")

    # Cell addresses use the bridge so sheet prefixes resolve (same as other cell tools).
    cell = CalcBridge(doc).get_cell_by_address(cell_address.strip())
    # Only the anchor cell is checked: LibreOffice decides how far the pasted HTML spreads.
    check_editable(doc, cell_range=cell)
    replaced = cell.getFormula() if cell.getType() == FORMULA else cell.getString()
    look = _look_of(cell)
    kept = direct_para_values(cell, _CELL_PROPS)
    other_cells_look = _look_of(doc.getStyleFamilies().getByName("CellStyles").getByName("Default"))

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
        step = "apply cell look"
        _apply_cell_look(temp_doc, look, other_cells_look)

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

        # Group the clear and the paste into one Ctrl+Z step; if the paste raises,
        # UndoStepOrRollback undoes the clear so the cell keeps its previous text.
        # Restore the user's active sheet and selection afterwards because
        # insertTransferable requires selecting the target cell first.
        with PreserveCalcView(doc):
            with UndoStepOrRollback(doc, _("WriterAgent: Insert HTML")):
                cell.getText().setString("")

                c_ctrl = doc.getCurrentController()
                step = "select cell"
                c_ctrl.select(cell)
                step = "insert transferable"
                # The Calc view (ScTabViewObj) is an XTransferableSupplier.
                c_ctrl.insertTransferable(transferable)
                step = "restore cell look"
                # Only the anchor cell: the paste does not report which other cells got text.
                _restore_cell_look(cell, look, kept)
    except ToolExecutionError:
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
