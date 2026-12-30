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
    assert "extra" in extra and "x" in extra
    missing = compare(before, "<text:p>%s</text:p><text:p>hotel text</text:p>" % _WORD, loose=True)
    assert "missing" in missing and "x" in missing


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


def test_known_does_not_excuse_the_users_document_or_an_error() -> None:
    assert known_reason("writer", "image_insert", "background, the user's document: -x") is None
    assert known_reason("calc", "sheet_create", 'cursor: answered {"status": "error", "code": "INTERNAL"}') is None
    assert known_reason("calc", "document_undo", "background, the user's document: -x") is not None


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
    for kind, tool, mode in KNOWN:
        assert mode in MODES
        assert tool in {name for name, _args in EDITS[kind] + KEEPS[kind]}
