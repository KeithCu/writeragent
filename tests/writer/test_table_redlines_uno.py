# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO coverage for tracked Writer table deletion recording."""

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from plugin.writer.table_redlines import _delete_redline_count, _deletion_recorded


@native_test
@with_native_doc("writer", reuse=False)
def test_nested_live_table_keeps_deletion_recorded_false_uno(ctx, doc):
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getEnd(), outer, False)
    host_cell = outer.getCellByName("A1")
    host_cell.setString("host")
    h_cur = host_cell.createTextCursor()
    h_cur.gotoStart(False)
    h_cur.gotoEnd(True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        h_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host_cell.insertTextContent(host_cell.getEnd(), inner, False)
    inner.getCellByName("A1").setString("live inner")

    before = _delete_redline_count(doc)
    assert before is not None
    assert _deletion_recorded(doc, before, [host_cell]) is False
