# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/mcp_live_fuzz.py check_session."""

from __future__ import annotations

from typing import Any

from scripts.mcp_live_fuzz import check_session


def _good_record() -> dict[str, Any]:
    return {
        "lo_running": True,
        "server_ok": True,
        "relaxed": False,
        "authors": {"b17q": "agent0", "u5az": "user"},
        "pings": [{"elapsed": 0.1, "ok": True}],
        "calls": [
            {
                "tool": "apply_content",
                "doc": "d0",
                "name": "b17q",
                "ok": True,
                "code": None,
                "elapsed": 0.4,
                "mutation": True,
            },
            {
                "tool": "insert_html",
                "doc": "d1",
                "name": "b22k",
                "ok": False,
                "code": "USER_IS_TYPING",
                "elapsed": 0.2,
                "mutation": True,
            },
        ],
        "user": [{"kind": "type", "doc": "d0", "name": "u5az", "text": "u5az xyz"}],
        "docs": [
            {
                "id": "d0",
                "kind": "writer",
                "closed": False,
                "start": "ANCHORd0\n",
                "end": "ANCHORd0\nb17q\nu5az xyz\n",
                "user_place": {"u5az": "u5az xyz"},
                "undo_steps": [{"removed": ["u5az"]}, {"removed": ["b17q"]}],
                "after_undo": "ANCHORd0\n",
                "undo_count": 2,
            },
            {
                "id": "d1",
                "kind": "calc",
                "closed": False,
                "start": "SHEET:Sheet1\n",
                "end": "SHEET:Sheet1\n",
                "user_place": {},
                "undo_steps": [],
                "after_undo": "SHEET:Sheet1\n",
                "undo_count": 0,
            },
        ],
    }


def test_check_session_accepts_a_good_record() -> None:
    assert check_session(_good_record()) == []


def test_check_session_flags_edit_in_the_wrong_document() -> None:
    record = _good_record()
    record["docs"][1]["end"] = "SHEET:Sheet1\nb17q\n"
    problems = check_session(record)
    assert any("another document" in item for item in problems)


def test_check_session_flags_edit_twice_in_its_document() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "ANCHORd0\nb17q\nb17q\nu5az xyz\n"
    problems = check_session(record)
    assert any("twice" in item for item in problems)


def test_check_session_flags_ok_edit_that_is_missing() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "ANCHORd0\nu5az xyz\n"
    problems = check_session(record)
    assert any("not in its document once" in item for item in problems)


def test_check_session_flags_failed_edit_that_changed_the_document() -> None:
    record = _good_record()
    record["docs"][1]["end"] = "SHEET:Sheet1\nb22k\n"
    problems = check_session(record)
    assert any("failed edit b22k" in item for item in problems)


def test_check_session_flags_split_user_text() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "ANCHORd0\nb17q\nu5 az xyz\n"
    record["docs"][0]["user_place"] = {"u5az": ""}
    problems = check_session(record)
    assert any("missing or split" in item for item in problems)


def test_check_session_flags_user_text_out_of_place() -> None:
    record = _good_record()
    record["docs"][0]["user_place"] = {"u5az": ""}
    problems = check_session(record)
    assert any("not in its place" in item for item in problems)


def test_check_session_flags_undo_that_mixes_authors() -> None:
    record = _good_record()
    record["docs"][0]["undo_steps"] = [{"removed": ["b17q", "u5az"]}]
    problems = check_session(record)
    assert any("more than one author" in item for item in problems)


def test_check_session_flags_document_not_restored_by_undo() -> None:
    record = _good_record()
    record["docs"][0]["after_undo"] = "ANCHORd0\nleftover\n"
    problems = check_session(record)
    assert any("not as it was at the start" in item for item in problems)


def test_check_session_skips_start_restore_when_undo_list_is_full() -> None:
    record = _good_record()
    record["docs"][0]["undo_count"] = 95
    record["docs"][0]["after_undo"] = "ANCHORd0\nleftover\n"
    assert check_session(record) == []


def test_check_session_flags_slow_call() -> None:
    record = _good_record()
    record["calls"][0]["elapsed"] = 8.5
    problems = check_session(record)
    assert any("over 8 s" in item for item in problems)


def test_check_session_flags_slow_libreoffice_ping() -> None:
    record = _good_record()
    record["pings"] = [{"elapsed": 3.5, "ok": True}]
    problems = check_session(record)
    assert any("within 3 s" in item for item in problems)


def test_check_session_flags_server_silent_at_end() -> None:
    record = _good_record()
    record["server_ok"] = False
    problems = check_session(record)
    assert any("did not answer at the end" in item for item in problems)


def test_check_session_flags_libreoffice_not_running() -> None:
    record = _good_record()
    record["lo_running"] = False
    problems = check_session(record)
    assert any("not running" in item for item in problems)


def test_check_session_unnamed_ok_edit_may_land_in_the_active_document() -> None:
    record = _good_record()
    record["calls"][0]["named"] = False
    record["calls"][0]["doc"] = "d1"
    assert check_session(record) == []


def test_check_session_relaxed_only_requires_no_leak_or_duplicate() -> None:
    record = _good_record()
    record["relaxed"] = True
    record["docs"][0]["end"] = "ANCHORd0\n"
    record["docs"][0]["user_place"] = {}
    record["docs"][0]["after_undo"] = "changed"
    record["docs"][0]["undo_steps"] = [{"removed": ["b17q", "u5az"]}]
    assert check_session(record) == []
