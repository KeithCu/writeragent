# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import options dialog."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from plugin.calc.spreadsheet_import.import_dialog import result_message


def test_result_message():
    success_title, success_msg = result_message({"summary": "SUMMARY-7", "failed_verifications": []})
    assert success_title
    assert "SUMMARY-7" in success_msg

    mismatch_title, mismatch_msg = result_message({
        "summary": "SUMMARY-7",
        "failed_verifications": [{"address": "B2", "message": "expected 10 got 20"}],
    })
    assert mismatch_title != success_title
    assert "SUMMARY-7" in mismatch_msg
    assert "1" in mismatch_msg
    assert "B2" in mismatch_msg
    assert "expected 10 got 20" in mismatch_msg


def test_result_message_is_translated(monkeypatch):
    import plugin.calc.spreadsheet_import.import_dialog as dlg_mod

    monkeypatch.setattr(dlg_mod, "_", lambda s: "«" + s)

    s_title, s_msg = result_message({"summary": "SUMMARY-7", "failed_verifications": []})
    assert s_title.startswith("«")
    assert s_msg.startswith("«")
    assert "SUMMARY-7" in s_msg

    m_title, m_msg = result_message({
        "summary": "SUMMARY-7",
        "failed_verifications": [{"address": "B2", "message": "expected 10 got 20"}],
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
    monkeypatch.setattr(dlg_mod, "load_writeragent_dialog", load)

    dlg_mod.show_import_dialog(object())

    assert "read-only" in shown.call_args.args[2]
    load.assert_not_called()
