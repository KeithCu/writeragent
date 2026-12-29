# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO: built-in Python cell editor Save stays on the cell it opened."""

from __future__ import annotations

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc


@native_test
@with_native_doc("calc")
def test_native_dialog_save_keeps_moved_ranges(ctx, doc):
    """Inserting a row moves the formula; dialog Save with unchanged Data keeps the new ranges."""
    from plugin.calc.python.cell_editor_ui import NativePythonCellEditorDialog
    from plugin.calc.python.editor import load_python_cell_editor
    from plugin.calc.python.formula_edit import PyFormula

    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 0).setValue(1)
    sheet.getCellByPosition(0, 1).setValue(2)
    cell = sheet.getCellByPosition(3, 4)
    cell.setFormula('=PY("result=1";A1:A2)')
    initial_code, parsed_parts, code_cell, code_ref = load_python_cell_editor(doc, cell)
    dlg = NativePythonCellEditorDialog(
        ctx,
        doc=doc,
        cell=cell,
        initial_code=initial_code,
        parsed_parts=parsed_parts,
        code_cell=code_cell,
        code_ref=code_ref,
    )
    try:
        assert dlg.is_open
        sheet.getRows().insertByIndex(0, 1)
        dlg._dlg.getControl("CodeEdit").getModel().Text = "result=2"
        dlg._save()
        stored = str(cell.getFormula() or "")
        parts = PyFormula.parse(stored)
        assert parts is not None, stored
        assert parts.code == "result=2", stored
        assert parts.data_args() == ["A2:A3"], stored
        assert int(cell.getCellAddress().Row) == 5
        assert str(dlg._dlg.getControl("CellAddr").getText() or "") == "D6"
    finally:
        dlg.close()
