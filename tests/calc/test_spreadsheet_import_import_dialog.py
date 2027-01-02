# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import options dialog."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.import_dialog import native_cells_text, result_message
from plugin.calc.spreadsheet_import.models import CellRecord, SheetModel

_NOTHING_LEFT = {"skipped": [], "pass_through": []}


def test_result_message():
    success_title, success_msg = result_message({"summary": "SUMMARY-7", "failed_verifications": [], "report": _NOTHING_LEFT})
    assert success_title
    assert "SUMMARY-7" in success_msg

    mismatch_title, mismatch_msg = result_message({
        "summary": "SUMMARY-7",
        "failed_verifications": [{"address": "B2", "message": "expected 10 got 20"}],
        "report": _NOTHING_LEFT,
    })
    assert mismatch_title != success_title
    assert "SUMMARY-7" in mismatch_msg
    assert "1" in mismatch_msg
    assert "B2" in mismatch_msg
    assert "expected 10 got 20" in mismatch_msg


def test_result_message_is_translated(monkeypatch):
    import plugin.calc.spreadsheet_import.import_dialog as dlg_mod

    monkeypatch.setattr(dlg_mod, "_", lambda s: "«" + s)

    s_title, s_msg = result_message({"summary": "SUMMARY-7", "failed_verifications": [], "report": _NOTHING_LEFT})
    assert s_title.startswith("«")
    assert s_msg.startswith("«")
    assert "SUMMARY-7" in s_msg

    m_title, m_msg = result_message({
        "summary": "SUMMARY-7",
        "failed_verifications": [{"address": "B2", "message": "expected 10 got 20"}],
        "report": _NOTHING_LEFT,
    })
    assert m_title.startswith("«")
    assert m_msg.startswith("«")
    assert "SUMMARY-7" in m_msg
    assert "B2" in m_msg


def test_read_only_document_is_not_converted(monkeypatch):
    # LibreOffice cannot copy a sheet of a read-only document (an Excel file saved as "read-only recommended").
    import plugin.calc.spreadsheet_import.import_dialog as dlg_mod

    doc = MagicMock()
    doc.isReadonly.return_value = True
    shown = MagicMock()
    load = MagicMock()
    monkeypatch.setattr(dlg_mod, "get_desktop", lambda _ctx: SimpleNamespace(getCurrentComponent=lambda: doc))
    monkeypatch.setattr(dlg_mod, "is_calc", lambda _doc: True)
    monkeypatch.setattr(dlg_mod, "msgbox", shown)
    monkeypatch.setattr(dlg_mod, "load_writeragent_dialog_detail", load)

    dlg_mod.show_import_dialog(object())

    assert "read-only" in shown.call_args.args[2]
    load.assert_not_called()


def test_dialog_converts_the_document_of_the_passed_frame(monkeypatch):
    # From the sidebar menu, the desktop's current component can be another document than the frame's.
    import plugin.calc.spreadsheet_import.import_dialog as dlg_mod

    active_doc, frame_doc, dlg = MagicMock(), MagicMock(), MagicMock()
    frame_doc.isReadonly.return_value = False
    active_doc.isReadonly.return_value = False
    frame = SimpleNamespace(getController=lambda: SimpleNamespace(getModel=lambda: frame_doc))
    convert = MagicMock(return_value={"summary": "SUMMARY-7", "failed_verifications": [], "report": _NOTHING_LEFT})
    monkeypatch.setattr(dlg_mod, "get_desktop", lambda _ctx: SimpleNamespace(getCurrentComponent=lambda: active_doc))
    monkeypatch.setattr(dlg_mod, "is_calc", lambda _doc: True)
    monkeypatch.setattr(dlg_mod, "CalcBridge", lambda doc: SimpleNamespace(get_active_sheet=lambda: doc.active_sheet))
    monkeypatch.setattr(dlg_mod, "msgbox", MagicMock())
    monkeypatch.setattr(dlg_mod, "load_writeragent_dialog_detail", lambda _name, _ctx: (dlg, None))
    monkeypatch.setattr(dlg_mod, "run_dialog_with_listeners", lambda _dlg, ok, _cancel: ok.actionPerformed(None))
    monkeypatch.setattr(dlg_mod, "run_sheet_conversion", convert)

    dlg_mod.show_import_dialog(object(), frame)

    assert convert.call_args.args == (frame_doc, frame_doc.active_sheet)


def test_a_dialog_that_does_not_load_shows_why(monkeypatch):
    import plugin.calc.spreadsheet_import.import_dialog as dlg_mod

    doc, shown = MagicMock(), MagicMock()
    doc.isReadonly.return_value = False
    monkeypatch.setattr(dlg_mod, "get_document_from_frame", lambda _frame: doc)
    monkeypatch.setattr(dlg_mod, "is_calc", lambda _doc: True)
    monkeypatch.setattr(dlg_mod, "CalcBridge", MagicMock())
    monkeypatch.setattr(dlg_mod, "msgbox", shown)
    monkeypatch.setattr(dlg_mod, "load_writeragent_dialog_detail", lambda _name, _ctx: (None, "XDL-FAILURE-7"))

    dlg_mod.show_import_dialog(MagicMock(), object())

    shown.assert_called_once()
    assert "XDL-FAILURE-7" in shown.call_args.args[2]


def test_result_message_lists_the_cells_that_stayed_and_why():
    model = SheetModel(
        sheet_name="S",
        used_range="A1:E9",
        cells={
            addr: CellRecord(address=addr, type=kind, value=1.0, formula=formula)
            for addr, kind, formula in (
                ("B2", "formula", "=OFFSET(A2;1;1)"),
                ("B3", "formula", "=ROUND(OFFSET(A3;1;1);2)"),
                ("C2", "formula", "=OFFSET(A2;1;2)"),
                ("C3", "formula", "=OFFSET(A3;1;2)"),
                ("E5", "formula", "=OFFSET(A5;1;1)"),
                ("D2", "formula", "=IFERROR(A2;0)"),
                ("D4", "array_formula", "{=A1:A3*2}"),
                ("D6", "formula", "=SUM(A1;#REF!)"),
                ("D7", "formula", "=A1*2"),
                ("D8", "formula", "=SUM(A1:A3)"),
            )
        },
    )
    _formulas, report = build_converted_output_model(model, vectorize=False)
    _title, text = result_message({"summary": report.summary(), "failed_verifications": [], "report": report.to_dict()})
    assert text.split("\n\n", 1)[1].splitlines() == [
        "Converted 1 / 10 formula cells (10.0%)",
        "",
        "These stayed Calc formulas:",
        "B2:C3, E5 (5): OFFSET is not converted here",
        "D2 (1): IFERROR is not converted here",
        "D4 (1): an array formula",
        "D6 (1): a link to another file, #REF! or something else that cannot be read",
        "1 formula(s) without a function, like =A1*2, stay as they are.",
    ]


def test_long_lists_of_cells_that_stayed_are_cut():
    skipped = [{"address": f"A{row}", "reason": "UNSUPPORTED_FUNCTION", "function": "INDIRECT"} for row in range(1, 41, 2)]
    skipped += [{"address": f"C{row}", "reason": "UNSUPPORTED_FUNCTION", "function": f"MYFUNC{row}"} for row in range(1, 15)]
    lines = native_cells_text({"skipped": skipped, "pass_through": [cell["address"] for cell in skipped]}).splitlines()
    assert lines[1] == "A1, A3, A5, A7, A9, A11, … (20): INDIRECT is not converted here"
    assert len(lines) == 14
    assert lines[-1] == "… and 3 more reasons"


def test_dialog_shows_user_text_for_protected_sheet(monkeypatch):
    import plugin.calc.spreadsheet_import.import_dialog as dlg_mod
    from plugin.framework.errors import CalcError

    doc, dlg, shown = MagicMock(), MagicMock(), MagicMock()
    doc.isReadonly.return_value = False
    monkeypatch.setattr(dlg_mod, "get_desktop", lambda _ctx: SimpleNamespace(getCurrentComponent=lambda: doc))
    monkeypatch.setattr(dlg_mod, "is_calc", lambda _doc: True)
    monkeypatch.setattr(dlg_mod, "CalcBridge", MagicMock())
    monkeypatch.setattr(dlg_mod, "msgbox", shown)
    monkeypatch.setattr(dlg_mod, "load_writeragent_dialog_detail", lambda _name, _ctx: (dlg, None))
    monkeypatch.setattr(dlg_mod, "run_dialog_with_listeners", lambda _dlg, ok, _cancel: ok.actionPerformed(None))
    monkeypatch.setattr(
        dlg_mod,
        "run_sheet_conversion",
        MagicMock(side_effect=CalcError("Ask the user before unprotecting it with sheet_protect.", code="CELLS_PROTECTED")),
    )

    dlg_mod.show_import_dialog(object())

    shown.assert_called_once()
    assert "sheet_protect" not in shown.call_args.args[2]
    assert "protected" in shown.call_args.args[2]
