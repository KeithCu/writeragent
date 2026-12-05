# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The one edit-protection guard (``edit_lock``) and the full-document protected-cell refusal.

``edit_lock`` covers protected, linked, hidden and index sections (through ``section_lock``)
and protected table cells, including host cells of nested tables.
"""
from typing import TYPE_CHECKING, Any

from plugin.framework.errors import ToolExecutionError
from plugin.writer.html_import import EditLock, in_header_footer, section_lock
from plugin.writer.table_grid import get_table, nesting_for, table_parent_text, writer_named_cells

if TYPE_CHECKING:
    from collections.abc import Sequence


def _protected_cells(table: Any, names: list[str]) -> list[str]:
    """The cells of *table* among *names* that are marked ``IsProtected``."""
    return [name for name in names if table.getCellByName(name).getPropertyValue("IsProtected")]


def _protected_with_hosts(doc: Any, table: Any, names: list[str], nesting: dict[str, Any]) -> list[str]:
    """Protected cells among *names*, plus protected host cells up the nesting chain.

    The UI refuses edits inside a protected host cell (``SwFrame::IsProtected``, ``trvlfrm.cxx``,
    which walks up through the host cell frames), whereas ``IsProtected`` is not inherited on UNO
    cells, so the hosts are read one by one.
    """
    cells = _protected_cells(table, names)
    while nesting["is_nested"]:
        host_name, host_cell = nesting["parent_table"], nesting["parent_cell"]
        host = get_table(doc, host_name)
        cells += ["%s of table '%s'" % (n, host_name) for n in _protected_cells(host, [host_cell])]
        nesting = nesting_for(doc, host, host_name)
    return cells


def edit_lock(
    doc: Any,
    text_range: Any,
    *,
    cells: "Sequence[str]" = (),
    table: Any = None,
    replacing: bool = False,
    check_enclosed_formatted_sections: bool = False,
) -> EditLock | None:
    """The one protection guard. None when editing at *text_range* changes no protected content.

    UNO writes and ``mergeRange`` (``SwDoc::MergeTable``, ``sw/source/core/docnode/ndtbl.cxx``,
    which checks only DDE tables) ignore protection, whereas Writer's UI disables these commands
    via ``SfxDisableFlags::SwOnProtectedCursor`` (``sw/sdi/_tabsh.sdi``, ``_textsh.sdi``) and
    ``SwPaM::HasReadonlySel``. Checks sections first (``section_lock``, skipped when the
    document has none), then the range's own cell, the extra *cells* of the same table (a row,
    column, block or whole table) and every host cell.

    Table tools pass *table* and include the target cell(s) in *cells*: they already hold both,
    and ``cell.getText().createTextCursorByRange(cell.getStart())`` returns ``None`` in UNO when
    a cell starts with a nested table.
    """
    if doc.getTextSections().hasElements() is True and (
        lock := section_lock(
            doc,
            text_range,
            replacing=replacing,
            check_enclosed_formatted_sections=check_enclosed_formatted_sections,
        )
    ) is not None:
        return lock
    if table is None:
        cursor = text_range.getText().createTextCursorByRange(text_range.getStart())
        table = cursor.getPropertyValue("TextTable")
        if table is None:
            return None
        own = cursor.getPropertyValue("Cell").getPropertyValue("CellName")
        names = list(dict.fromkeys([own, *cells]))
    else:
        names = list(dict.fromkeys(cells))
    name = table.getName()
    protected = _protected_with_hosts(doc, table, names, nesting_for(doc, table, name))
    if not protected:
        return None
    own_set = set(names)
    subject = ", ".join(f"{c} of table '{name}'" if c in own_set else c for c in protected)
    return EditLock(
        "CELLS_PROTECTED",
        subject,
        f"Protected cell(s) {subject} block this edit; nothing was changed. "
        "Ask the user to unprotect them first (Table > Unprotect Cells); do not change protected cells.",
    )


def raise_if_protected_cells(model: Any) -> None:
    """Refuse full_document when any body table has a protected cell.

    Uses the top-left cell's ``ParentText`` (``table.getAnchor().getText()`` is
    always None) so ``in_header_footer`` skips header/footer tables, including
    nested ones, while still checking body tables.
    """
    tables = model.getTextTables()
    if not tables.hasElements():
        return
    protected: list[str] = []
    for name in tables.getElementNames():
        table = tables.getByName(name)
        if in_header_footer(table_parent_text(table)):
            continue
        for cell_name in _protected_cells(table, writer_named_cells(table)):
            protected.append(f"{cell_name} of table '{name}'")
    if protected:
        raise ToolExecutionError(
            "Document has protected table cell(s) (%s) and target='full_document' would delete them; "
            "nothing was changed. Edit the text outside them with target='search' "
            "(old_content, or anchors that do not span a protected cell). "
            "Only if the user wants them replaced, ask the user to unprotect the cells first (Table > Unprotect Cells)."
            % ", ".join(protected),
            code="CELLS_PROTECTED",
        )
