# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tables an empty search replacement deletes instead of leaving an empty shell: the decision (every cell empty or wholly matched) and the result fields."""

from __future__ import annotations

from typing import Any

from plugin.framework.errors import uno_read
from plugin.framework.uno_context import uno_same
from plugin.writer import html_import
from plugin.writer.table_nesting import cell_hosted_table_names


def table_deletion_result(names: list[str], tracked: bool) -> dict[str, Any]:
    """Result fields when an empty replacement removed the table, not just its text."""
    label = ", ".join("'%s'" % name for name in names)
    if tracked:
        message = (
            "Table %s marked for deletion as a tracked change: it stays in the document, "
            "struck through, until the user accepts the change."
            % label
        )
    elif len(names) == 1:
        message = "Table %s deleted." % label
    else:
        message = "Tables deleted: %s." % label
    return {
        "status": "ok",
        "message": message,
        "table_deleted": names[0] if len(names) == 1 else names,
    }


def table_and_name(found: Any) -> tuple[Any, str | None]:
    """The TextTable and name for a search match, or (None, None) when not in a cell."""
    table = uno_read(lambda: found.getText().createTextCursorByRange(found.getStart()).getPropertyValue("TextTable"), None)
    if table is None:
        return None, None
    return table, uno_read(lambda: table.getName(), "") or None


def _range_in_cell(found: Any, cell: Any) -> bool:
    """True when *found* lies in *cell*.

    PyUNO hands out distinct wrappers for one cell, so identity is checked with
    ``uno_same`` and then by asking the cell to build a cursor at the match.
    A match in a different cell raises instead of building that cursor.
    """

    def same_text() -> bool:
        return bool(uno_same(found.getText(), cell))

    def cursor_fits() -> bool:
        cell.createTextCursorByRange(found.getStart())
        return True

    return uno_read(same_text, False) or uno_read(cursor_fits, False)


def _match_is_whole_cell(found: Any, cell: Any, cell_text: str) -> bool:
    if not _range_in_cell(found, cell):
        return False
    return uno_read(lambda: found.getString().strip() == cell_text, False)


def _empty_replacement_clears_table(table: Any, matches: list[Any]) -> bool:
    """True when every cell is empty (text and objects) or fully covered by *matches*.

    Unreadable cells, hosted nested tables, and cells holding a picture, frame, shape,
    chart, field, note, comment, bookmark, or control return False so the caller edits
    text instead of deleting a table that still carries content.
    """
    cell_names: list[Any] = uno_read(lambda: list(table.getCellNames()), [])
    if not cell_names:
        return False

    for cell_name in cell_names:
        cell = uno_read(lambda: table.getCellByName(cell_name), None)
        if cell is None or cell_hosted_table_names(cell):
            return False
        if html_import.inventory_range_objects(
            None, cell, check_sections=False, include_paragraph_anchored=True
        ):
            return False
        # Raw text, pending deletions included: a cell that still holds a pending change is
        # not an empty shell, so an empty replacement must not delete the whole table.
        text = uno_read(lambda: cell.getString().strip(), None)
        if text is None:
            return False
        if not text:
            continue
        if not any(_match_is_whole_cell(found, cell, text) for found in matches):
            return False
    return True


def writer_tables_emptied_by_matches(ranges: list[Any], content: Any) -> list[tuple[Any, str]]:
    """Tables whose last text this empty replacement removes.

    Asked to delete a table, agents empty its text with
    apply_content and get status ok — the shell stays and
    the agent reports success. A hint on every empty cell is the
    wrong signal: clearing one cell of a fee table is a normal
    edit. The table goes only when every cell is already empty or
    one of *ranges* is that cell's entire text. A table that hosts
    a nested table is left alone (the host-cell wipe refusal still
    applies). A non-empty replacement returns [].
    """
    if str(content or "").strip():
        return []
    grouped: dict[str, tuple[Any, list[Any]]] = {}
    for found in ranges:
        table, name = table_and_name(found)
        if not name:
            continue
        grouped.setdefault(name, (table, []))[1].append(found)
    emptied: list[tuple[Any, str]] = []
    for name, (table, matches) in grouped.items():
        if _empty_replacement_clears_table(table, matches):
            emptied.append((table, name))
    return emptied
