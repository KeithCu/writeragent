# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/mcp_typing_check.py and its table of calls."""

from __future__ import annotations

from scripts.mcp_typing_check import KINDS, MODES, WORD, compare
from scripts.mcp_typing_check_cases import EDITS, KEEPS, KNOWN, LEFT_OUT

_WORD = "".join(WORD)


def test_compare_names_the_first_differences() -> None:
    assert compare("<a><b/></a>", "<a><b/></a>") == ""
    assert compare("<text:p>%s</text:p>" % _WORD, "<text:p>qxu</text:p>") == "-text:p>%s +text:p>qxu" % _WORD


def test_loose_compare_allows_another_place_but_no_broken_word() -> None:
    before = "<p><x/>%s</p>" % _WORD
    assert compare(before, "<p>%s<x/></p>" % _WORD, loose=True) == ""
    assert compare(before, "<p>qxu<x/></p>", loose=True) == "the user's word is not in it once"
    assert compare(before, "<p>%s</p><p>%s</p><x/>" % (_WORD, _WORD), loose=True) == "the user's word is not in it once"
    assert "x" in compare(before, "<p>%s<x/><x/></p>" % _WORD, loose=True)


def test_tables_agree() -> None:
    for kind in KINDS:
        tools = {tool for tool, _args in EDITS[kind] + KEEPS[kind]}
        assert not tools & set(LEFT_OUT)
        assert not {name.removeprefix(kind + ":") for name in LEFT_OUT if ":" in name} & tools
    for kind, tool, mode in KNOWN:
        assert mode in MODES
        assert tool in {name for name, _args in EDITS[kind] + KEEPS[kind]}
