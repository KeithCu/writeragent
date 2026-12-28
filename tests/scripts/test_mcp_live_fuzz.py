# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/mcp_live_fuzz.py check_session and request errors."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from typing import Any

from scripts.mcp_live_fuzz import UnoPipe, _http_json, check_session


def _call(name: str | None, **kw: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "tool": "apply_content",
        "doc": "d0",
        "named": True,
        "name": name,
        "replaces": None,
        "ok": True,
        "code": None,
        "elapsed": 0.4,
        "timeout": False,
        "disconnected": False,
        "mutation": True,
    }
    entry.update(kw)
    return entry


def _doc(doc_id: str = "d0", kind: str = "writer", **kw: Any) -> dict[str, Any]:
    start = "USERd0\nANCHORd0\n" if kind == "writer" else "SHEET:Sheet1\n"
    if doc_id != "d0" and kind == "writer":
        start = "USER%s\nANCHOR%s\n" % (doc_id, doc_id)
    entry: dict[str, Any] = {
        "id": doc_id,
        "kind": kind,
        "closed": False,
        "user_closed": False,
        "relaxed": False,
        "extra": False,
        "error": "",
        "start": start,
        "end": start,
        "user_line": ("USER%s" % doc_id) if kind == "writer" else "",
        "undo_steps": [],
        "after_undo": start,
        "undo_count": 0,
    }
    entry.update(kw)
    return entry


def _good_record() -> dict[str, Any]:
    return {
        "lo_running": True,
        "server_ok": True,
        "authors": {"b17q": "agent0", "u5az": "user"},
        "pings": [{"elapsed": 0.1, "ok": True}],
        "thread_errors": [],
        "calls": [
            _call("b17q"),
            _call(
                "b22k",
                tool="insert_html",
                doc="d1",
                ok=False,
                code="USER_IS_TYPING",
                elapsed=0.2,
            ),
        ],
        "user": [
            {
                "kind": "type",
                "doc": "d0",
                "name": "u5az",
                "text": "u5az xyz",
                "row": 0,
                "sheet": "",
            }
        ],
        "docs": [
            _doc(
                "d0",
                end="USERd0 u5az xyz\nANCHORd0\nb17q\n",
                undo_steps=[
                    {"after": "USERd0\nANCHORd0\nb17q\n"},
                    {"after": "USERd0\nANCHORd0\n"},
                ],
                after_undo="USERd0\nANCHORd0\n",
                undo_count=2,
            ),
            _doc("d1", kind="calc"),
        ],
    }


def test_check_session_accepts_a_good_record() -> None:
    assert check_session(_good_record()) == []


def test_check_session_flags_edit_in_the_wrong_document() -> None:
    record = _good_record()
    record["docs"][1]["end"] = "SHEET:Sheet1\nSheet1.B1:b17q\n"
    problems = check_session(record)
    assert any("another document" in item for item in problems)


def test_check_session_flags_edit_twice_in_its_document() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb17q\nb17q\n"
    problems = check_session(record)
    assert any("twice" in item for item in problems)


def test_check_session_flags_ok_edit_that_is_missing() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\n"
    problems = check_session(record)
    assert any("not in its document once" in item for item in problems)


def test_check_session_flags_failed_edit_that_changed_the_document() -> None:
    record = _good_record()
    record["docs"][1]["end"] = "SHEET:Sheet1\nSheet1.B1:b22k\n"
    problems = check_session(record)
    assert any("failed edit b22k" in item for item in problems)


def test_check_session_flags_split_user_text() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0 u5 az xyz\nANCHORd0\nb17q\n"
    problems = check_session(record)
    assert any("missing or split" in item for item in problems)


def test_check_session_flags_user_text_out_of_place() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0\nANCHORd0\nu5az xyz\nb17q\n"
    problems = check_session(record)
    assert any("not in its place" in item for item in problems)


def test_check_session_flags_undo_that_mixes_authors() -> None:
    record = _good_record()
    record["docs"][0]["undo_steps"] = [{"after": "USERd0\nANCHORd0\n"}]
    problems = check_session(record)
    assert any("more than one author" in item for item in problems)


def test_check_session_flags_document_not_restored_by_undo() -> None:
    record = _good_record()
    record["docs"][0]["after_undo"] = "USERd0\nANCHORd0\nleftover\n"
    problems = check_session(record)
    assert any("not as it was at the start" in item for item in problems)


def test_check_session_skips_start_restore_when_undo_list_is_full() -> None:
    record = _good_record()
    record["docs"][0]["undo_count"] = 95
    record["docs"][0]["after_undo"] = "USERd0\nANCHORd0\nleftover\n"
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


def test_check_session_relaxed_is_per_document() -> None:
    record = _good_record()
    record["docs"][0]["relaxed"] = True
    record["docs"][0]["end"] = "USERd0\nANCHORd0\n"
    record["docs"][0]["after_undo"] = "changed"
    record["docs"][0]["undo_steps"] = [{"after": "USERd0\nANCHORd0\n"}]
    record["docs"][1]["end"] = "SHEET:Sheet1\n"
    record["calls"].append(_call("b33m", doc="d1", tool="write_range"))
    record["authors"]["b33m"] = "agent1"
    problems = check_session(record)
    assert any("not in its document once" in item for item in problems)


def test_check_session_unnamed_ok_edit_skips_present_when_a_document_closed() -> None:
    record = _good_record()
    record["calls"][0]["named"] = False
    record["docs"][1]["closed"] = True
    record["docs"][1]["user_closed"] = True
    record["docs"][1]["end"] = ""
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\n"
    problems = check_session(record)
    assert not any("not in its document once" in item for item in problems)


def test_check_session_accepts_a_replaced_name_that_is_gone() -> None:
    record = _good_record()
    record["authors"] = {"b2cc": "agent0", "u5az": "user"}
    record["calls"] = [
        _call("b1aa"),
        _call("b2cc", replaces="b1aa"),
        record["calls"][1],
    ]
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb2cc\n"
    record["docs"][0]["undo_steps"] = [
        {"after": "USERd0\nANCHORd0\nb2cc\n"},
        {"after": "USERd0\nANCHORd0\nb1aa\n"},
        {"after": "USERd0\nANCHORd0\n"},
    ]
    record["docs"][0]["undo_count"] = 3
    assert check_session(record) == []


def test_check_session_flags_a_replaced_name_that_is_still_there() -> None:
    record = _good_record()
    record["authors"] = {"b1aa": "agent0", "b2cc": "agent0", "u5az": "user"}
    record["calls"] = [
        _call("b1aa"),
        _call("b2cc", replaces="b1aa"),
        record["calls"][1],
    ]
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb1aa\nb2cc\n"
    problems = check_session(record)
    assert any("still in the document" in item or "not in its document once" in item for item in problems)


def test_check_session_counts_plain_insert_before_the_anchor() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0 u5az xyz\nb17qANCHORd0\n"
    record["docs"][0]["undo_steps"] = [
        {"after": "USERd0\nANCHORd0\nb17q\n"},
        {"after": "USERd0\nANCHORd0\n"},
    ]
    assert check_session(record) == []


def test_check_session_flags_plain_insert_before_the_anchor_when_duplicated() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0 u5az xyz\nb17qANCHORd0\nb17q\n"
    problems = check_session(record)
    assert any("twice" in item for item in problems)


def test_check_session_accepts_user_line_when_agent_text_is_at_the_end() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb17q"
    assert check_session(record) == []


def test_check_session_flags_user_text_glued_to_agent_text() -> None:
    record = _good_record()
    record["docs"][0]["end"] = "USERd0\nANCHORd0\nb17qu5az xyz\n"
    problems = check_session(record)
    assert any("not in its place" in item for item in problems)


def test_check_session_accepts_calc_word_in_column_a() -> None:
    record = _good_record()
    record["user"] = [
        {
            "kind": "type",
            "doc": "d1",
            "name": "u5az",
            "text": "u5az xyz",
            "row": 3,
            "sheet": "Sheet1",
        }
    ]
    record["docs"][1]["end"] = "SHEET:Sheet1\nSheet1.A3:u5az xyz\n"
    record["docs"][1]["undo_steps"] = [{"after": "SHEET:Sheet1\n"}]
    record["docs"][1]["after_undo"] = "SHEET:Sheet1\n"
    record["docs"][1]["undo_count"] = 1
    record["docs"][0]["end"] = "USERd0\nANCHORd0\nb17q\n"
    record["docs"][0]["undo_steps"] = [{"after": "USERd0\nANCHORd0\n"}]
    record["docs"][0]["undo_count"] = 1
    record["authors"] = {"b17q": "agent0", "u5az": "user"}
    assert check_session(record) == []


def test_check_session_flags_calc_word_in_the_wrong_column() -> None:
    record = _good_record()
    record["user"] = [
        {
            "kind": "type",
            "doc": "d1",
            "name": "u5az",
            "text": "u5az xyz",
            "row": 3,
            "sheet": "Sheet1",
        }
    ]
    record["docs"][1]["end"] = "SHEET:Sheet1\nSheet1.C3:u5az xyz\n"
    record["docs"][0]["end"] = "USERd0\nANCHORd0\nb17q\n"
    problems = check_session(record)
    assert any("not in its place" in item for item in problems)


def test_check_session_flags_a_session_with_no_ok_edit() -> None:
    record = _good_record()
    record["calls"] = [
        _call("b%d" % idx, ok=False, code="INVALID_PARAM") for idx in range(4)
    ]
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\n"
    record["authors"] = {"u5az": "user"}
    problems = check_session(record)
    assert any("no successful edit" in item for item in problems)


def test_check_session_flags_a_session_with_no_user_action() -> None:
    record = _good_record()
    record["user"] = []
    record["docs"][0]["end"] = "USERd0\nANCHORd0\nb17q\n"
    record["authors"] = {"b17q": "agent0"}
    problems = check_session(record)
    assert any("no user action" in item for item in problems)


def test_check_session_flags_undo_that_takes_half_a_user_word() -> None:
    record = _good_record()
    record["docs"][0]["undo_steps"] = [
        {"after": "USERd0 u5az xy\nANCHORd0\n"},
        {"after": "USERd0\nANCHORd0\n"},
    ]
    problems = check_session(record)
    assert any("more than one author" in item for item in problems)


def test_check_session_unnamed_twice_in_one_document_is_not_another_document() -> None:
    record = _good_record()
    record["calls"][0]["named"] = False
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb17q\nb17q\n"
    problems = check_session(record)
    assert any("twice" in item for item in problems)
    assert not any("another document" in item for item in problems)


def test_check_session_skips_failed_edit_check_after_timeout() -> None:
    record = _good_record()
    record["calls"][1]["ok"] = False
    record["calls"][1]["timeout"] = True
    record["calls"][1]["elapsed"] = 8.1
    record["docs"][1]["end"] = "SHEET:Sheet1\nSheet1.B1:b22k\n"
    problems = check_session(record)
    assert any("over 8 s" in item for item in problems)
    assert not any("failed edit b22k" in item for item in problems)


def test_check_session_counts_unnamed_edit_in_the_startup_window() -> None:
    record = _good_record()
    record["calls"][0]["named"] = False
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\n"
    record["docs"].append(
        _doc(
            "other0",
            extra=True,
            start="\n",
            end="b17q\n",
            user_line="",
            after_undo="",
        )
    )
    assert check_session(record) == []


def test_uno_pipe_times_out_when_the_helper_never_answers() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    pipe = UnoPipe(proc)
    timed_out = False
    try:
        try:
            pipe.request({"op": "ping"}, timeout=0.2)
        except TimeoutError:
            timed_out = True
        assert timed_out
        dead = False
        try:
            pipe.request({"op": "ping"}, timeout=0.2)
        except RuntimeError:
            dead = True
        assert dead
    finally:
        proc.kill()
        proc.wait()
        pipe.close()


def test_http_json_reports_a_dropped_connection() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = int(server.getsockname()[1])

    def _drop() -> None:
        conn, _addr = server.accept()
        conn.close()

    thread = threading.Thread(target=_drop)
    thread.start()
    dropped = False
    try:
        try:
            _http_json("http://127.0.0.1:%d/mcp" % port, body={"jsonrpc": "2.0"}, timeout=2.0)
        except ConnectionError:
            dropped = True
        except TimeoutError:
            dropped = False
        assert dropped
    finally:
        thread.join()
        server.close()
