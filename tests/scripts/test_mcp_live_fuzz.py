# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/mcp_live_fuzz.py check_session and request errors."""

from __future__ import annotations

import random
import socket
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from scripts.mcp_live_fuzz import (
    McpClient,
    Session,
    UnoPipe,
    _find_window,
    _http_json,
    check_session,
    run_session,
)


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
    assert any("still in the document" in item for item in problems)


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
            after_undo="\n",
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


def test_list_tools_reports_a_server_error(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    replies = iter(
        [
            (200, {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "a"}]}}, {}),
            (
                504,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "error": {"code": -32000, "message": "main thread timed out"},
                },
                {},
            ),
        ]
    )
    monkeypatch.setattr(fuzz, "_http_json", lambda *_args, **_kwargs: next(replies))
    client = McpClient("http://127.0.0.1:1")
    assert client.list_tools(5.0) == ["a"]
    with pytest.raises(RuntimeError, match="HTTP 504.*main thread timed out"):
        client.list_tools(5.0)


def _load_uno_helper() -> Any:
    # The helper imports NoConnectException at module level; pytest's uno mock
    # does not provide com.sun.star.connection.
    if "com.sun.star.connection" not in sys.modules:
        conn = types.ModuleType("com.sun.star.connection")
        conn.NoConnectException = type("NoConnectException", (Exception,), {})
        sys.modules["com.sun.star.connection"] = conn
    import scripts.mcp_live_fuzz_uno as helper

    return helper


def test_refresh_open_drops_a_closed_document_without_reading_it() -> None:
    helper_mod = _load_uno_helper()

    class _Open:
        RuntimeUID = "uid-d0"

    class _Disposed:
        @property
        def RuntimeUID(self) -> str:
            raise RuntimeError("DisposedException")

    helper = helper_mod.Helper.__new__(helper_mod.Helper)
    helper.docs = {"d0": _Open(), "d1": _Disposed()}
    helper.uids = {"d0": "uid-d0", "d1": "uid-d1"}
    helper._open_models = lambda: [helper.docs["d0"]]
    reply = helper.refresh_open()
    assert reply["open"] == ["d0"]
    assert list(helper.docs) == ["d0"]
    assert "errors" not in reply


def test_calc_dump_lists_chart_names() -> None:
    helper_mod = _load_uno_helper()

    class _Addr:
        StartRow = 0
        EndRow = 0
        StartColumn = 0
        EndColumn = 0

    class _Cursor:
        def gotoStartOfUsedArea(self, _flag: bool) -> None:
            return None

        def gotoEndOfUsedArea(self, _flag: bool) -> None:
            return None

        def getRangeAddress(self) -> _Addr:
            return _Addr()

    class _Cell:
        def getString(self) -> str:
            return ""

        def getAnnotation(self) -> None:
            return None

    class _Sheet:
        def getName(self) -> str:
            return "Sheet1"

        def createCursor(self) -> _Cursor:
            return _Cursor()

        def getCellByPosition(self, _col: int, _row: int) -> _Cell:
            return _Cell()

        def getCharts(self) -> Any:
            return types.SimpleNamespace(getElementNames=lambda: ("b0aa",))

        def getDrawPage(self) -> Any:
            shape = types.SimpleNamespace(Name="")
            return types.SimpleNamespace(getCount=lambda: 1, getByIndex=lambda _idx: shape)

    class _Sheets:
        def getCount(self) -> int:
            return 1

        def getByIndex(self, _idx: int) -> _Sheet:
            return _Sheet()

    dump = helper_mod._calc_dump(types.SimpleNamespace(getSheets=lambda: _Sheets()))
    assert "CHART:b0aa" in dump.splitlines()
    record = _good_record()
    record["calls"] = [_call("b0aa", tool="chart_upsert", doc="d1")]
    record["authors"] = {"b0aa": "agent0", "u5az": "user"}
    record["docs"][1]["end"] = dump
    record["docs"][1]["undo_steps"] = [{"after": "SHEET:Sheet1\n"}]
    record["docs"][1]["after_undo"] = "SHEET:Sheet1\n"
    record["docs"][1]["undo_count"] = 1
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\n"
    record["docs"][0]["undo_steps"] = [{"after": "USERd0\nANCHORd0\n"}]
    record["docs"][0]["undo_count"] = 1
    assert check_session(record) == []


def test_check_session_reports_only_a_failed_dump() -> None:
    record = _good_record()
    record["docs"][0]["end"] = None
    record["docs"][0]["after_undo"] = None
    record["docs"][0]["error"] = "dump failed"
    record["docs"][0]["undo_steps"] = []
    problems = check_session(record)
    assert problems == ["document d0 could not be read: dump failed"]


def test_check_session_skips_unread_end_after_a_crash_record() -> None:
    record = _good_record()
    for doc in record["docs"]:
        doc["end"] = None
        doc["after_undo"] = None
        doc["undo_steps"] = []
    problems = check_session(record)
    assert not any("not in its document once" in item for item in problems)
    assert not any("missing or split" in item for item in problems)
    assert not any("not as it was at the start" in item for item in problems)


class _FakeUno:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.created: list[dict[str, Any]] = []
        self.snaps = 0

    def request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        op = payload["op"]
        if op == "create_docs":
            self.created = []
            for spec in payload["docs"]:
                item = dict(spec)
                item["uid"] = "uid-" + spec["id"]
                item["url"] = spec.get("save_path") or ""
                item["saved"] = bool(spec.get("save_path"))
                self.created.append(item)
            return {"ok": True, "docs": [dict(item) for item in self.created]}
        if op == "snapshot":
            self.snaps += 1
            if self.mode == "dead" and self.snaps > 1:
                raise RuntimeError("UNO helper pipe is dead")
            docs = []
            for item in self.created:
                text = (
                    "USER%s\nANCHOR%s\n" % (item["id"], item["id"])
                    if item["kind"] == "writer"
                    else "SHEET:Sheet1\n"
                )
                entry: dict[str, Any] = {
                    "id": item["id"],
                    "kind": item["kind"],
                    "text": text,
                    "extra": False,
                }
                if self.mode == "dump" and self.snaps > 1 and item["id"] == self.created[0]["id"]:
                    entry["text"] = ""
                    entry["error"] = "dump failed"
                docs.append(entry)
            if self.mode == "startup":
                docs.append({"id": "other0", "kind": "writer", "text": "", "extra": True})
            if self.mode == "startup_start_error":
                extra: dict[str, Any] = {
                    "id": "other0",
                    "kind": "writer",
                    "text": "" if self.snaps == 1 else "held",
                    "extra": True,
                }
                if self.snaps == 1:
                    extra["error"] = "dump failed"
                docs.append(extra)
            return {"ok": True, "docs": docs}
        if op == "refresh_open":
            return {"ok": True, "open": [item["id"] for item in self.created]}
        if op == "undo_all":
            if self.mode == "undo_fail":
                return {"ok": False, "error": "undo exploded"}
            docs = []
            for item in self.created:
                text = (
                    "USER%s\nANCHOR%s\n" % (item["id"], item["id"])
                    if item["kind"] == "writer"
                    else "SHEET:Sheet1\n"
                )
                docs.append(
                    {
                        "id": item["id"],
                        "undo_count": 0,
                        "steps": [],
                        "after": text,
                    }
                )
            if self.mode == "startup":
                docs.append({"id": "other0", "undo_count": 1, "steps": [{"after": "left"}], "after": "left"})
            if self.mode == "startup_start_error":
                docs.append({"id": "other0", "undo_count": 1, "steps": [{"after": "held"}], "after": "held"})
            return {"ok": True, "docs": docs}
        if op == "quit":
            return {"ok": True, "quit": True}
        raise RuntimeError("unexpected op %s" % op)


def test_run_session_puts_crash_first_and_skips_unread_ends(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import scripts.mcp_live_fuzz as fuzz

    monkeypatch.setattr(fuzz, "SESSION_SEC", 0)
    monkeypatch.setattr(fuzz, "office_pids_for_home", lambda _home: [1])
    monkeypatch.setattr(fuzz.McpClient, "health", lambda self, timeout: True)
    monkeypatch.setattr(fuzz.Session, "run_agent", lambda self, idx, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "run_user", lambda self, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "ping_loop", lambda self, deadline: None)
    _record, problems = run_session(
        seed=1,
        env={},
        uno=_FakeUno("dead"),
        base_url="http://127.0.0.1:1",
        files_dir=tmp_path / "docs",
        home_dir=tmp_path / "home",
    )
    assert problems[0].startswith("session crashed:")
    assert not any("not in its document once" in item for item in problems)
    assert not any("missing or split" in item for item in problems)
    assert not any("not as it was at the start" in item for item in problems)


def test_run_session_failed_dump_reports_only_the_read_error(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import scripts.mcp_live_fuzz as fuzz

    monkeypatch.setattr(fuzz, "SESSION_SEC", 0)
    monkeypatch.setattr(fuzz, "office_pids_for_home", lambda _home: [1])
    monkeypatch.setattr(fuzz.McpClient, "health", lambda self, timeout: True)
    monkeypatch.setattr(fuzz.Session, "run_agent", lambda self, idx, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "run_user", lambda self, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "ping_loop", lambda self, deadline: None)
    uno = _FakeUno("dump")
    record, problems = run_session(
        seed=1,
        env={},
        uno=uno,
        base_url="http://127.0.0.1:1",
        files_dir=tmp_path / "docs",
        home_dir=tmp_path / "home",
    )
    failed_id = uno.created[0]["id"]
    failed = next(doc for doc in record["docs"] if doc["id"] == failed_id)
    assert failed["end"] is None
    assert "document %s could not be read: dump failed" % failed_id in problems
    assert not any("not in its document once" in item for item in problems)
    assert not any("missing or split" in item for item in problems)
    assert not any("not as it was at the start" in item for item in problems)


def test_replace_keeps_the_old_name_in_authors(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    session = Session(env={}, uno=None, base_url="http://x", allow_undo=False)
    session.docs = [
        {
            "id": "d0",
            "kind": "writer",
            "title": "T",
            "uid": "u0",
            "url": "",
            "anchor": "ANCHORd0",
            "closed": False,
        }
    ]
    session.body_names[(0, "d0")] = ["b1aa"]
    session.authors["b1aa"] = "agent0"

    class _FakeClient:
        def __init__(self, _base: str) -> None:
            return None

        def initialize(self, timeout: float) -> None:
            return None

        def call(
            self,
            tool: str,
            arguments: dict[str, Any],
            *,
            document_url: str | None,
            timeout: float,
        ) -> tuple[dict[str, Any], float]:
            return {"status": "ok"}, 0.01

    monkeypatch.setattr(fuzz, "McpClient", _FakeClient)
    monkeypatch.setattr(session, "_pick_doc", lambda rng, kind=None: session.docs[0])
    monkeypatch.setattr(session, "_target", lambda rng, doc: ("u0", None))
    monkeypatch.setattr(
        session,
        "_plan_call",
        lambda rng, doc, agent_idx, name, col, block_col, row: (
            "apply_content",
            {"content": [name], "target": "search", "old_content": "b1aa"},
            True,
            "b1aa",
            True,
        ),
    )
    monkeypatch.setattr(fuzz.time, "sleep", lambda _seconds: None)
    ticks = {"n": 0}

    def _mono() -> float:
        ticks["n"] += 1
        return 0.0 if ticks["n"] < 8 else 100.0

    monkeypatch.setattr(fuzz.time, "monotonic", _mono)
    session.run_agent(0, 1.0, random.Random(0))
    assert "b1aa" in session.authors
    assert any(name != "b1aa" for name in session.authors)


def test_check_session_undo_sees_a_replaced_edit() -> None:
    record = _good_record()
    record["authors"] = {"b1aa": "agent0", "b2cc": "agent0", "u5az": "user"}
    record["calls"] = [
        _call("b1aa"),
        _call("b2cc", replaces="b1aa"),
        record["calls"][1],
    ]
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb2cc\n"
    record["docs"][0]["undo_steps"] = [
        {"after": "USERd0 u5az xyz\nANCHORd0\nb1aa\n"},
        {"after": "USERd0\nANCHORd0\n"},
    ]
    record["docs"][0]["undo_count"] = 3
    problems = check_session(record)
    assert any("more than one author" in item for item in problems)


def test_check_session_ignores_a_leftover_name_in_the_startup_window() -> None:
    record = _good_record()
    record["docs"].append(
        _doc(
            "other0",
            extra=True,
            start="b17q\n",
            end="b17q\n",
            user_line="",
            undo_steps=[],
            after_undo="b17q\n",
        )
    )
    assert check_session(record) == []


def test_check_session_flags_a_dialog_that_did_not_close() -> None:
    record = _good_record()
    record["user"].append(
        {"kind": "dialog", "doc": "d0", "dialog": "find", "opened": True, "closed": False}
    )
    problems = check_session(record)
    assert any("dialog did not close" in item for item in problems)


def test_user_dialog_records_opened_and_closed(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    keys: list[str] = []
    waits: list[float] = []
    active = {"name": "T"}

    def fake_xdotool(_env: dict[str, str], *args: str) -> None:
        if args and args[0] == "key":
            keys.append(args[-1])
            if args[-1] == "ctrl+h":
                active["name"] = "Find"
            if args[-1] == "Escape":
                active["name"] = "T"

    def fake_wait(predicate: Any, timeout: float) -> bool:
        waits.append(timeout)
        return bool(predicate())

    monkeypatch.setattr(fuzz, "_xdotool", fake_xdotool)
    monkeypatch.setattr(fuzz, "_active_window_name", lambda _env: active["name"])
    monkeypatch.setattr(fuzz, "_wait_until", fake_wait)
    session = Session(env={}, uno=None, base_url="", allow_undo=False)
    session.docs = [{"id": "d0", "title": "T", "kind": "writer"}]
    rng = random.Random(0)
    monkeypatch.setattr(rng, "choice", lambda _seq: "find")
    session._user_dialog(session.docs[0], rng)
    assert session.user == [
        {"kind": "dialog", "doc": "d0", "dialog": "find", "opened": True, "closed": True}
    ]
    assert len(waits) == 2
    assert keys == ["ctrl+h", "Escape"]


def test_user_dialog_records_a_dialog_that_stayed_open(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    active = {"name": "T"}

    def fake_xdotool(_env: dict[str, str], *args: str) -> None:
        if args and args[-1] == "ctrl+h":
            active["name"] = "Find"

    monkeypatch.setattr(fuzz, "_xdotool", fake_xdotool)
    monkeypatch.setattr(fuzz, "_active_window_name", lambda _env: active["name"])
    monkeypatch.setattr(fuzz, "_wait_until", lambda predicate, timeout: bool(predicate()))
    session = Session(env={}, uno=None, base_url="", allow_undo=False)
    session.docs = [{"id": "d0", "title": "T", "kind": "writer"}]
    rng = random.Random(0)
    monkeypatch.setattr(rng, "choice", lambda _seq: "find")
    session._user_dialog(session.docs[0], rng)
    assert session.user[0]["opened"] is True
    assert session.user[0]["closed"] is False


def test_find_window_lets_an_xdotool_timeout_raise(monkeypatch: Any) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="xdotool", timeout=5)

    monkeypatch.setattr(subprocess, "run", boom)
    raised = False
    try:
        _find_window({}, "T")
    except subprocess.TimeoutExpired:
        raised = True
    assert raised


def test_user_close_does_not_treat_an_xdotool_timeout_as_gone(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="xdotool", timeout=5)

    monkeypatch.setattr(fuzz, "_xdotool", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(fuzz, "_find_window", boom)
    monkeypatch.setattr(fuzz, "_active_window_name", lambda _env: "B")
    monkeypatch.setattr(fuzz, "_wait_until", lambda predicate, timeout: bool(predicate()))
    session = Session(env={}, uno=None, base_url="", allow_undo=False)
    session.docs = [
        {"id": "d0", "title": "A", "closed": False},
        {"id": "d1", "title": "B", "closed": False},
    ]
    raised = False
    try:
        session._user_close(session.docs[1])
    except subprocess.TimeoutExpired:
        raised = True
    assert raised
    assert session.docs[1].get("closed") is False
    assert session.docs[1].get("user_closed") is not True
    assert session.user == []


def test_check_session_keeps_a_seen_problem_when_another_document_is_unread() -> None:
    leak = _good_record()
    leak["docs"][1]["end"] = "SHEET:Sheet1\nSheet1.B1:b17q\n"
    leak["docs"].append(_doc("d2", end=None, after_undo=None, error="dump failed"))
    leak_problems = check_session(leak)
    assert any("another document" in item for item in leak_problems)

    failed = _good_record()
    failed["calls"][0]["named"] = False
    failed["calls"].append(_call("b1cc", named=False, ok=False, code="X"))
    failed["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb17q\nb1cc\n"
    failed["docs"].append(_doc("d2", end=None, after_undo=None, error="dump failed"))
    failed_problems = check_session(failed)
    assert any("failed edit b1cc" in item for item in failed_problems)


def test_run_session_raises_when_undo_all_answers_not_ok(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import scripts.mcp_live_fuzz as fuzz

    monkeypatch.setattr(fuzz, "SESSION_SEC", 0)
    monkeypatch.setattr(fuzz, "office_pids_for_home", lambda _home: [1])
    monkeypatch.setattr(fuzz.McpClient, "health", lambda self, timeout: True)
    monkeypatch.setattr(fuzz.Session, "run_agent", lambda self, idx, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "run_user", lambda self, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "ping_loop", lambda self, deadline: None)
    _record, problems = run_session(
        seed=1,
        env={},
        uno=_FakeUno("undo_fail"),
        base_url="http://127.0.0.1:1",
        files_dir=tmp_path / "docs",
        home_dir=tmp_path / "home",
    )
    assert problems[0].startswith("session crashed:")
    assert "undo exploded" in problems[0]


def test_check_session_flags_a_close_that_did_not_finish() -> None:
    record = _good_record()
    record["user"].append({"kind": "close", "doc": "d1", "gone": False})
    problems = check_session(record)
    assert any("document did not close: d1" in item for item in problems)


def test_user_dialog_waits_for_a_real_window_name(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    keys: list[str] = []
    t0 = time.monotonic()
    escaped = {"done": False}

    def fake_xdotool(_env: dict[str, str], *args: str) -> None:
        if args and args[0] == "key":
            keys.append(args[-1])
            if args[-1] == "Escape":
                escaped["done"] = True

    def fake_active(_env: dict[str, str]) -> str:
        if time.monotonic() - t0 < 0.1:
            return ""
        if escaped["done"]:
            return "T"
        return "Find and Replace"

    monkeypatch.setattr(fuzz, "DIALOG_WAIT_SEC", 0.5)
    monkeypatch.setattr(fuzz, "_xdotool", fake_xdotool)
    monkeypatch.setattr(fuzz, "_active_window_name", fake_active)
    session = Session(env={}, uno=None, base_url="", allow_undo=False)
    session.docs = [{"id": "d0", "title": "T", "kind": "writer"}]
    rng = random.Random(0)
    monkeypatch.setattr(rng, "choice", lambda _seq: "find")
    session._user_dialog(session.docs[0], rng)
    assert session.user[0]["opened"] is True
    assert session.user[0]["closed"] is True
    assert keys == ["ctrl+h", "Escape"]


def test_user_close_marks_the_document_when_the_window_is_gone(monkeypatch: Any) -> None:
    import scripts.mcp_live_fuzz as fuzz

    monkeypatch.setattr(fuzz, "_xdotool", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(fuzz, "_find_window", lambda _env, _title: None)
    monkeypatch.setattr(fuzz, "_active_window_name", lambda _env: "")
    monkeypatch.setattr(fuzz, "_wait_until", lambda predicate, timeout: bool(predicate()))
    session = Session(env={}, uno=None, base_url="", allow_undo=False)
    session.docs = [
        {"id": "d0", "title": "A", "closed": False},
        {"id": "d1", "title": "B", "closed": False},
    ]
    session._user_close(session.docs[1])
    assert session.docs[1]["closed"] is True
    assert session.docs[1]["user_closed"] is True
    assert session.user == [{"kind": "close", "doc": "d1", "gone": True}]


def test_check_session_flags_mixed_undo_after_part_of_a_word_was_undone() -> None:
    record = _good_record()
    record["docs"][0]["undo_steps"] = [
        {"after": "USERd0 u5az \nANCHORd0\nb17q\n"},
        {"after": "USERd0 u5az\nANCHORd0\n"},
        {"after": "USERd0\nANCHORd0\n"},
    ]
    problems = check_session(record)
    assert problems == ["undo step took back more than one author"]


def test_check_session_replaced_name_ignores_an_old_one_in_the_startup_window() -> None:
    record = _good_record()
    record["authors"] = {"b1aa": "agent0", "b2cc": "agent0", "u5az": "user"}
    record["calls"] = [
        _call("b1aa", named=False),
        _call("b2cc", named=False, replaces="b1aa"),
        record["calls"][1],
    ]
    record["docs"][0]["end"] = "USERd0 u5az xyz\nANCHORd0\nb2cc\n"
    record["docs"][0]["undo_steps"] = []
    record["docs"].append(
        _doc("other0", extra=True, start="b1aa\n", end="b1aa\n", user_line="", after_undo="b1aa\n")
    )
    assert check_session(record) == []


def _startup_window(**kw: Any) -> dict[str, Any]:
    return _doc("other0", extra=True, start="", end="b0aa\nb1bb", user_line="", undo_count=1, **kw)


def test_check_session_checks_undo_in_the_startup_window() -> None:
    record = _good_record()
    record["authors"].update({"b0aa": "agent0", "b1bb": "agent1"})
    record["docs"].append(_startup_window(undo_steps=[{"after": ""}], after_undo=""))
    assert check_session(record) == ["undo step took back more than one author"]
    record["docs"][-1] = _startup_window(
        undo_steps=[{"after": "b0aa"}, {"after": "left"}], after_undo="left"
    )
    assert check_session(record) == ["document other0 is not as it was at the start"]


def test_undo_all_undoes_the_startup_window(monkeypatch: Any) -> None:
    helper_mod = _load_uno_helper()

    class _FakeDoc:
        def __init__(self, uid: str, texts: list[str], hidden: bool = False) -> None:
            self.RuntimeUID = uid
            self.texts = texts
            self.hidden = hidden

        def supportsService(self, _name: str) -> bool:
            return False

        def getCurrentController(self) -> Any:
            hidden = self.hidden
            frame = types.SimpleNamespace(
                getPropertyValue=lambda name: hidden if name == "IsHidden" else None
            )
            return types.SimpleNamespace(getFrame=lambda: frame)

        def getUndoManager(self) -> Any:
            return types.SimpleNamespace(
                isUndoPossible=lambda: len(self.texts) > 1,
                undo=self.texts.pop,
                getAllUndoActionTitles=lambda: self.texts[1:],
            )

    planned = _FakeDoc("uid-d0", ["p", "p1"])
    startup = _FakeDoc("uid-start", ["", "b0aa"])
    hidden = _FakeDoc("uid-hidden", ["x\nb0c2\n"], hidden=True)
    monkeypatch.setattr(helper_mod, "_dump", lambda doc: doc.texts[-1])
    helper = helper_mod.Helper.__new__(helper_mod.Helper)
    helper.docs = {"d0": planned}
    helper.uids = {"d0": "uid-d0"}
    helper._open_models = lambda: [hidden, startup, planned]
    assert [(d["id"], d["extra"], d["text"]) for d in helper.snapshot()["docs"]] == [
        ("d0", False, "p1"),
        ("other0", True, "b0aa"),
    ]
    undone = {d["id"]: d for d in helper.undo_all()["docs"]}
    assert "other1" not in undone
    assert undone["d0"]["after"] == "p"
    assert undone["other0"]["steps"] == [{"after": ""}]
    assert hidden.texts == ["x\nb0c2\n"]


def test_run_session_records_the_undo_of_the_startup_window(monkeypatch: Any, tmp_path: Path) -> None:
    import scripts.mcp_live_fuzz as fuzz

    monkeypatch.setattr(fuzz, "SESSION_SEC", 0)
    monkeypatch.setattr(fuzz, "office_pids_for_home", lambda _home: [1])
    monkeypatch.setattr(fuzz.McpClient, "health", lambda self, timeout: True)
    monkeypatch.setattr(fuzz.Session, "run_agent", lambda self, idx, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "run_user", lambda self, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "ping_loop", lambda self, deadline: None)
    _record, problems = run_session(
        seed=1,
        env={},
        uno=_FakeUno("startup"),
        base_url="http://127.0.0.1:1",
        files_dir=tmp_path / "docs",
        home_dir=tmp_path / "home",
    )
    assert "document other0 is not as it was at the start" in problems


def test_run_session_keeps_a_startup_window_start_read_error(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import scripts.mcp_live_fuzz as fuzz

    monkeypatch.setattr(fuzz, "SESSION_SEC", 0)
    monkeypatch.setattr(fuzz, "office_pids_for_home", lambda _home: [1])
    monkeypatch.setattr(fuzz.McpClient, "health", lambda self, timeout: True)
    monkeypatch.setattr(fuzz.Session, "run_agent", lambda self, idx, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "run_user", lambda self, deadline, rng: None)
    monkeypatch.setattr(fuzz.Session, "ping_loop", lambda self, deadline: None)
    _record, problems = run_session(
        seed=1,
        env={},
        uno=_FakeUno("startup_start_error"),
        base_url="http://127.0.0.1:1",
        files_dir=tmp_path / "docs",
        home_dir=tmp_path / "home",
    )
    assert "document other0 could not be read: dump failed" in problems
