# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for plugin/writer/table_redlines.py."""
from types import SimpleNamespace

from plugin.writer.table_redlines import _pending_insertions


def test_pending_insertions_detects_inserted_table_spans():
    class _Node:
        def __init__(self, name, is_table):
            self._name = name
            self._is_table = is_table

        def supportsService(self, svc):
            return self._is_table and svc == "com.sun.star.text.TextTable"

        def getName(self):
            return self._name

    def _redline(rtype, start, end, author="Alice"):
        props = {"RedlineType": rtype, "RedlineStart": start, "RedlineEnd": end, "RedlineAuthor": author}
        return SimpleNamespace(getPropertyValue=lambda k: props[k])

    def _doc_with(redlines):
        def _enum():
            items = list(redlines)
            return SimpleNamespace(
                hasMoreElements=lambda: bool(items),
                nextElement=lambda: items.pop(0),
            )

        return SimpleNamespace(
            getRedlines=lambda: SimpleNamespace(
                getCount=lambda: len(redlines),
                createEnumeration=_enum,
            )
        )

    names = ["T1", "T2", "T3"]
    t2 = _Node("T2", True)
    t3 = _Node("T3", True)
    body = _Node("body", False)
    cell = _Node("A1", False)

    assert _pending_insertions(_doc_with([_redline("Insert", t2, body, "Alice")]), names) == {"T2": "Alice", "T3": "Alice"}
    assert _pending_insertions(_doc_with([_redline("Insert", t2, t3, "Bob")]), names) == {"T2": "Bob"}
    assert _pending_insertions(_doc_with([_redline("Insert", cell, body)]), names) == {}
    assert _pending_insertions(_doc_with([_redline("Delete", t2, body)]), names) == {}
