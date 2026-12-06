# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for emptied-table detection and deletion results (plugin/writer/emptied_tables.py)."""
from types import SimpleNamespace

from plugin.writer.emptied_tables import (
    table_and_name,
    table_deletion_result,
    writer_tables_emptied_by_matches,
)


class _Cell:
    def __init__(self, text, table=None):
        self.text = text
        self.table = table

    def getString(self):
        return self.text

    def getText(self):
        return self

    def getStart(self):
        return None

    def createTextCursorByRange(self, start):
        return self

    def getPropertyValue(self, name):
        if name == "TextTable":
            return self.table
        return None


class _Match:
    def __init__(self, cell, text=None):
        self.cell = cell
        self._text = cell.getString() if text is None else text

    def getText(self):
        return self.cell

    def getString(self):
        return self._text

    def getStart(self):
        return None


def _names(ranges, content):
    return [name for _table, name in writer_tables_emptied_by_matches(ranges, content)]


def _single_cell_table(name, cell_text):
    cell = _Cell(cell_text)
    table = SimpleNamespace(
        getName=lambda: name,
        getCellNames=lambda: ["A1"],
        getCellByName=lambda _cell_name: cell,
    )
    cell.table = table
    return table, cell


def test_a_body_match_and_a_hostile_range_delete_nothing():
    class _Body:
        def getText(self):
            raise RuntimeError("disposed")

    assert _names([_Body()], "") == []
    body = _Cell("paragraph")
    body.table = None
    assert _names([_Match(body)], "") == []


def test_empty_replacement_keeps_a_table_whose_cell_holds_a_pending_deletion():
    """Visible text "nova" with "velha" pending deletion is not an empty shell: deleting "nova"
    must edit the text, not delete the table."""
    _table, cell = _single_cell_table("T1", "celula novavelha")
    assert writer_tables_emptied_by_matches([_Match(cell, "celula nova")], "") == []


def test_empty_replacement_deletes_a_table_whose_only_text_is_matched():
    table, cell = _single_cell_table("T1", "celula nova")
    assert writer_tables_emptied_by_matches([_Match(cell, "celula nova")], "") == [(table, "T1")]


def test_table_and_name_cell_body_and_unnamed_table():
    table, cell = _single_cell_table("T1", "hello")
    assert table_and_name(_Match(cell)) == (table, "T1")

    body = _Cell("paragraph", table=None)
    assert table_and_name(_Match(body)) == (None, None)

    unnamed_table, unnamed_cell = _single_cell_table("", "hello")
    assert table_and_name(_Match(unnamed_cell)) == (unnamed_table, None)


def test_table_deletion_result_names_one_or_many():
    single = table_deletion_result(["A"], False)
    assert single["status"] == "ok"
    assert single["table_deleted"] == "A"
    assert "A" in single["message"]

    many = table_deletion_result(["A", "B"], False)
    assert many["status"] == "ok"
    assert many["table_deleted"] == ["A", "B"]

    tracked = table_deletion_result(["A"], True)
    assert tracked["status"] == "ok"
    assert tracked["table_deleted"] == "A"
    assert tracked["message"] != single["message"]
