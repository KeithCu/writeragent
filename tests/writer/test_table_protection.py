# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer table cell protection guards."""
from types import SimpleNamespace

from plugin.writer.table_protection import raise_if_protected_cells
from tests.writer.table_fakes import FakeBodyText, FakeTable, FakeWriterDoc


def test_raise_if_protected_cells_skips_header_and_nested_header_tables():
    header = FakeBodyText(impl="SwXHeadFootText")
    hdr_table = FakeTable(1, 1, protected={"A1"}, name="HdrTable", anchor_text=header)
    hdr_table.getAnchor = lambda: SimpleNamespace(getText=lambda: None)

    hdr_cell = SimpleNamespace(
        getImplementationName=lambda: "SwXCell",
        getPropertyValue=lambda prop: header if prop == "ParentText" else None,
    )
    nested_hdr_table = FakeTable(1, 1, protected={"A1"}, name="NestedHdrTable", anchor_text=hdr_cell)
    nested_hdr_table.getAnchor = lambda: SimpleNamespace(getText=lambda: None)

    doc = FakeWriterDoc({"HdrTable": hdr_table, "NestedHdrTable": nested_hdr_table})
    raise_if_protected_cells(doc)
