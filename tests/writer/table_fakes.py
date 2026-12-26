# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared Writer table fakes for table_grid, table_protection, and specialized/tables unit tests."""
from types import SimpleNamespace

from plugin.tests.testing_utils import FakeUndoManager, FakeUnoEnum
from plugin.writer.range_copy import writer_cell_position


def _col_letters(col_idx: int) -> str:
    """0-based column index -> spreadsheet letters (0->A, 25->Z, 26->AA)."""
    s = ""
    n = col_idx
    while True:
        s = chr(ord("A") + n % 26) + s
        n = n // 26 - 1
        if n < 0:
            break
    return s


def _cell_name(col_idx: int, row_idx: int) -> str:
    """0-based (col, row) -> A1-style name (col 0/row 0 -> 'A1')."""
    return "%s%d" % (_col_letters(col_idx), row_idx + 1)


class FakeBand:
    def __init__(self, n, seps_fn=None):
        self.n = n
        self.inserts = []
        self.removes = []
        self._seps_fn = seps_fn

    def getCount(self):
        return self.n

    def getByIndex(self, idx):
        positions = self._seps_fn(idx) if self._seps_fn is not None else []
        seps = [SimpleNamespace(Position=p) for p in positions]
        return SimpleNamespace(
            getPropertyValue=lambda prop: seps if prop == "TableColumnSeparators" else None,
        )

    def insertByIndex(self, idx, count):
        self.inserts.append((idx, count))
        self.n += count

    def removeByIndex(self, idx, count):
        self.removes.append((idx, count))
        self.n -= count


class FakeTable:
    def __init__(self, rows, cols, cells=None, name="T", anchor_text=None, cell_names=None, seps_by_row=None, row_spans=None, protected=None):
        self._cols = FakeBand(cols)
        self._cells = cells or {}
        self._name = name
        self._anchor_text = anchor_text
        # When set, do not invent a full rectangle — merged/covered names stay absent.
        self._explicit_names = cell_names
        self._seps_by_row = seps_by_row or {}
        self._row_spans = row_spans or {}
        self._protected = set(protected or ())
        self._rows = FakeBand(rows, seps_fn=self._row_separators)

    def _row_separators(self, row_idx):
        if row_idx in self._seps_by_row:
            return list(self._seps_by_row[row_idx])
        if self._explicit_names is not None:
            count = sum(
                1 for n in self._explicit_names
                if "." not in n and (pos := writer_cell_position(n)) is not None and pos[1] == row_idx
            )
            ncols = max(count, 1)
        else:
            ncols = self._cols.n
        return [10000 * c // ncols for c in range(1, ncols)]

    def getName(self):
        return self._name

    def initialize(self, rows, cols):
        self._rows = FakeBand(rows)
        self._cols = FakeBand(cols)

    def getAnchor(self):
        if self._anchor_text is None:
            raise RuntimeError("no anchor")
        # LibreOffice's SwXTextTable anchor reports getText() == None; table_nesting.table_parent_text
        # reads the top-left cell's ParentText instead.
        return SimpleNamespace(getText=lambda: None)

    def getRows(self):
        return self._rows

    def getColumns(self):
        return self._cols

    def getCellNames(self):
        if self._explicit_names is not None:
            return list(self._explicit_names)
        return [
            "%s%d" % (chr(ord("A") + c), r + 1)
            for r in range(self._rows.n) for c in range(self._cols.n)
        ]

    def getCellByName(self, name):
        if self._explicit_names is not None and name not in self._explicit_names:
            raise RuntimeError("no cell %s" % name)
        return SimpleNamespace(
            getString=lambda: self._cells.get(name, ""),
            setString=lambda v: self._cells.__setitem__(name, v),
            getPropertyValue=lambda prop: (
                self._row_spans.get(name, 1)
                if prop == "RowSpan"
                else (
                    name in self._protected
                    if prop == "IsProtected"
                    else (self._anchor_text if prop == "ParentText" else None)
                )
            ),
        )

    def getCellByPosition(self, col, row):
        return self.getCellByName(_cell_name(col, row))


class FakeBodyText:
    def __init__(self, impl="SwXBodyText"):
        self._impl = impl
        self.inserts = []
        self.removed = []

    def getImplementationName(self):
        return self._impl

    def getEnd(self):
        return "BODY_END"

    def insertTextContent(self, cursor, table, absorb):
        self.inserts.append((cursor, table, absorb))

    def removeTextContent(self, table):
        self.removed.append(table)


class FakeWriterDoc:
    """Minimal Writer doc for table_insert / table_delete unit tests."""

    def __init__(self, tables, *, body=None, view_cursor=None, view_error=None):
        self._tables_map = tables
        self._body = body or FakeBodyText()
        self._view_cursor = view_cursor
        self._view_error = view_error
        self._next = 1
        self.created = []

    def getTextTables(self):
        return FakeTables(self._tables_map)

    def getTextFields(self):
        return SimpleNamespace(createEnumeration=lambda: FakeUnoEnum([]), refresh=lambda: None)

    def getTextSections(self):
        return SimpleNamespace(hasElements=lambda: False)

    def getText(self):
        return self._body

    def createInstance(self, unused_service):
        name = "Table%d" % self._next
        self._next += 1
        table = FakeTable(1, 1, name=name)
        self.created.append(table)
        return table

    def getCurrentController(self):
        if self._view_error is not None:
            raise self._view_error
        return SimpleNamespace(getViewCursor=lambda: self._view_cursor)

    def getUndoManager(self):
        if not hasattr(self, "_undo_manager"):
            self._undo_manager = FakeUndoManager()
        return self._undo_manager


class FakeTables:
    def __init__(self, mapping):
        self._m = mapping

    def hasElements(self):
        return bool(self._m)

    def getElementNames(self):
        return list(self._m.keys())

    def hasByName(self, n):
        return n in self._m

    def getByName(self, n):
        return self._m[n]
