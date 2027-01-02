# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/mcp_typing_check.py and its table of calls."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import scripts.mcp_typing_check as mtc
from scripts.mcp_typing_check import KINDS, MODES, WORD, Checker, compare, known_reason, main
from scripts.mcp_typing_check_cases import EDITS, KEEPS, KNOWN, LEFT_OUT

_WORD = "".join(WORD)


def test_compare_names_the_first_differences() -> None:
    assert compare("<a><b/></a>", "<a><b/></a>") == ""
    assert compare("<text:p>%s</text:p>" % _WORD, "<text:p>qxu</text:p>") == "-text:p>%s +text:p>qxu" % _WORD


def test_loose_compare_allows_another_place_but_no_broken_word() -> None:
    before = "<text:p><x/>%s</text:p><text:p>hotel text</text:p>" % _WORD
    assert compare(before, "<text:p>%s<x/></text:p><text:p>hotel text</text:p>" % _WORD, loose=True) == ""
    assert compare(before, "<text:p>qxu<x/>zkwvjqxzu</text:p><text:p>hotel text</text:p>", loose=True) == ""
    assert compare(before, "<text:p>qxu</text:p><x/><text:p>zkwvjqxzu</text:p><text:p>hotel text</text:p>", loose=True) == "the user's word is not in it once"
    assert compare(before, "<text:p>%s</text:p><x/>" % _WORD, loose=True) == "other text differs"
    assert compare(before, "<text:p>oldword%s</text:p><x/><text:p>hotel text</text:p>" % _WORD, loose=True) == "other text differs"
    assert compare(before, "<text:p>qxu<x/></text:p><text:p>hotel text</text:p>", loose=True) == "the user's word is not in it once"
    assert compare(before, "<text:p>%s</text:p><text:p>%s</text:p><x/><text:p>hotel text</text:p>" % (_WORD, _WORD), loose=True) == "the user's word is not in it once"
    extra = compare(before, "<text:p>%s<x/><x/></text:p><text:p>hotel text</text:p>" % _WORD, loose=True)
    assert extra == "other elements: extra {'x': 1}"
    missing = compare(before, "<text:p>%s</text:p><text:p>hotel text</text:p>" % _WORD, loose=True)
    assert missing == "other elements: missing {'x': 1}"


def test_background_is_compared_exactly_for_cursor_tools(monkeypatch: Any) -> None:
    monkeypatch.setattr(mtc, "capture_screenshot", lambda _dest: None)
    call = next(item for item in EDITS["writer"] if item[0] == "table_insert")
    expected = '<text:p text:style-name="P1">%s</text:p><table:table/><text:p text:style-name="H">hotel</text:p>' % _WORD
    got = '<table:table/><text:p text:style-name="P9">%s</text:p><text:p text:style-name="P9">hotel</text:p>' % _WORD
    checker = Checker.__new__(Checker)
    checker.kind = "writer"
    checker.untouched = "<text:p>untouched</text:p>"
    checker.out_dir = Path(".")
    monkeypatch.setattr(checker, "alone", lambda _call: ({"status": "ok"}, expected))
    monkeypatch.setattr(checker, "while_typing", lambda _call, _mode: ({"status": "ok"}, got, checker.untouched))
    monkeypatch.setattr(checker, "uno", lambda _op, **_args: {"ok": True})
    problems = checker.check(call, ["background"])
    assert any(problem.startswith("background:") for problem in problems)
    assert checker.refused == []


def test_a_refused_undo_is_checked_and_not_reported_for_the_next_call(monkeypatch: Any) -> None:
    monkeypatch.setattr(mtc, "capture_screenshot", lambda _dest: None)
    call = next(item for item in KEEPS["calc"] if item[0] == "document_undo")
    whole = "<text:p>%s</text:p>" % _WORD
    checker = Checker.__new__(Checker)
    checker.kind = "calc"
    checker.untouched = whole
    checker.out_dir = Path(".")
    monkeypatch.setattr(checker, "alone", lambda _call: ({"status": "ok"}, whole))
    monkeypatch.setattr(checker, "while_typing", lambda _call, _mode: ({"status": "error", "code": "USER_IS_TYPING"}, "<text:p>qxu</text:p>", whole))
    monkeypatch.setattr(checker, "uno", lambda _op, **_args: {"ok": True})
    assert checker.check(call, ["cursor"]) == ["cursor: the user's word is not in it once"]
    assert checker.refused == ["cursor"]
    monkeypatch.setattr(checker, "alone", lambda _call: ({"status": "error"}, whole))
    checker.check(call, ["cursor"])
    assert checker.refused == []


def test_known_does_not_excuse_the_users_document_or_an_error(monkeypatch: Any) -> None:
    assert known_reason("writer", "image_insert", "background: -x", {"path": "@PNG@"}) is None
    monkeypatch.setitem(KNOWN, ("writer", "image_insert", "background"), "x")
    assert known_reason("writer", "image_insert", "background: -x", {}) == "x"
    assert known_reason("writer", "image_insert", "background, the user's document: -x", {}) is None
    assert known_reason("calc", "sheet_create", 'cursor: answered {"status": "error", "code": "INTERNAL"}', {}) is None
    assert known_reason("calc", "document_undo", "background, the user's document: -x", {}) is not None


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("insert_structure", {"structure_type": "rows", "start": 1}, True),
        ("insert_structure", {"structure_type": "columns", "start": "A"}, True),
        ("delete_structure", {"structure_type": "rows", "start": 1, "confirm": True}, True),
        ("insert_structure", {"structure_type": "rows", "start": 20}, False),
        ("insert_structure", {"structure_type": "columns", "start": "G"}, False),
        ("delete_structure", {"structure_type": "rows", "start": 5, "confirm": True}, False),
    ],
)
@pytest.mark.parametrize("mode", ("cursor", "selection"))
def test_known_only_excuses_calc_structure_calls_that_move_a3(tool: str, args: dict[str, Any], expected: bool, mode: str) -> None:
    assert (known_reason("calc", tool, f"{mode}: -x", args) is not None) is expected


def test_known_calc_structure_calls_do_not_excuse_background() -> None:
    assert known_reason("calc", "insert_structure", "background: -x", {"structure_type": "rows", "start": 1}) is None


def test_main_rejects_an_unknown_tool() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--tool", "sort_rnge"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as mode_exc:
        main(["--mode", "cells"])
    assert mode_exc.value.code == 2


def test_tables_agree() -> None:
    for kind in KINDS:
        tools = {tool for tool, _args in EDITS[kind] + KEEPS[kind]}
        assert not tools & set(LEFT_OUT)
        assert not {name.removeprefix(kind + ":") for name in LEFT_OUT if ":" in name} & tools
    for entry in KNOWN:
        kind, tool, mode = entry[:3]
        assert mode in MODES
        calls = [call_args for name, call_args in EDITS[kind] + KEEPS[kind] if name == tool]
        assert calls
        if len(entry) == 4:
            assert any(all(call_args.get(arg) == value for arg, value in entry[3]) for call_args in calls)
