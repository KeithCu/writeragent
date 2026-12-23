# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for what stops a VBA function from being converted."""

from __future__ import annotations

import pytest

from plugin.calc.vba_import.parser import parse_module
from plugin.calc.vba_import.scope import Blocker, Project, Reason, blockers


def _found(body: str, header: str = "Function F(a, rng As Range)", rest: str = "") -> list[tuple[int, Reason, str]]:
    found = blockers(Project([parse_module("Module1", f"{header}\n{body}\nEnd Function\n{rest}")]))
    return [(b.line, b.reason, b.word) for b in found["f"]]


@pytest.mark.parametrize(
    "body",
    [
        "Dim x As Double\nx = Round(Abs(a), 2)\nF = IIf(x > 1, VBA.Left(a, 1), vbNullString)",
        "For Each c In rng\nIf Not IsEmpty(c.Value) Then n = n + 1\nNext\nF = n / rng.Rows.Count + rng.Cells(1, 2).Value + rng(3)",
        "Dim cell As Range\nFor Each cell In rng.Cells\nF = F + cell\nNext",
        "F = RATE * Half(a)",
        "On Error GoTo Failed\nF = 1 / a\nExit Function\nFailed: F = 0",
    ],
)
def test_takes_values_and_returns_one(body):
    assert _found(body, rest="Const RATE = 2\nFunction Half(x): Half = x / 2: End Function") == []


@pytest.mark.parametrize(
    ("body", "reason", "word"),
    [
        ("F = 1 +", Reason.SYNTAX, "+"),
        ('F = Worksheets("Rates").Range("A1").Value', Reason.CELLS, "Worksheets"),
        ("F = Application.ActiveSheet.Name", Reason.CELLS, "Application.ActiveSheet.Name"),
        ("F = [B1]", Reason.CELLS, "[B1]"),
        ("F = Application.Min(a, 1)", Reason.WORKSHEET_FUNCTION, "Application.Min"),
        ("F = Application.WorksheetFunction.Sum(a)", Reason.WORKSHEET_FUNCTION, "Sum"),
        ("F = Application.Caller.Row", Reason.EXCEL, "Application.Caller.Row"),
        ("F = rng.Interior.Color", Reason.OBJECT, "rng.Interior.Color"),
        ("Dim d As New Dictionary", Reason.OBJECT, "d As Dictionary"),
        ('F = Dir("*.txt")', Reason.OUTSIDE, "Dir"),
        ("F = Tick()", Reason.OUTSIDE, "Tick"),
        ("MsgBox a", Reason.DIALOG, "MsgBox"),
        ("total = total + a", Reason.STATE, "total"),
        ("For Each total In rng\ntotal = 1\nNext", Reason.STATE, "total"),
        ("Static n", Reason.STATE, "Static"),
        ("Application.Volatile", Reason.CHANGES, "Application.Volatile"),
        ("F = Now", Reason.CHANGES, "Now"),
        ("rng.Value = 1", Reason.WRITES, "rng.Value"),
        ("[A1] = a", Reason.CELLS, "[A1]"),
        ("[A1:B2] = a\nF = 1", Reason.CELLS, "[A1:B2]"),
        ("For [C1] = 1 To 3\nNext", Reason.CELLS, "[C1]"),
        ("rng(2) = 1", Reason.WRITES, "rng"),
        ("On Error Resume Next", Reason.JUMP, "On Error Resume Next"),
        ("GoTo Done", Reason.JUMP, "GoTo Done"),
        ("GoSub Done", Reason.STATEMENT, "GoSub"),
        ("F = Missing2(a)", Reason.UNKNOWN, "Missing2"),
        ("Helper a", Reason.CALLS, "Helper"),
    ],
)
def test_first_blocker(body, reason, word):
    found = _found(body, rest='Dim total\nPrivate Declare Function Tick Lib "k" () As Long\nSub Helper(x)\nEnd Sub\n')
    assert found[0] == (2, reason, word)


@pytest.mark.parametrize("body", ["If a Then\nF = 1\nElseIf Now Then\nEnd If", "Select Case a\nCase 1\nCase Now\nEnd Select", "Do\nF = 1\nF = Now\nLoop"])
def test_the_line_is_that_of_the_condition(body):
    assert _found(body) == [(4, Reason.CHANGES, "Now")]


def test_blocked_by_the_signature():
    assert _found("", "Function F(ws As Worksheet) As String()") == [(1, Reason.OBJECT, "ws As Worksheet"), (1, Reason.ARRAY_RESULT, "F")]


def test_a_function_that_calls_a_blocked_one_is_blocked():
    modules = [parse_module("One", "Function F(a)\nF = G(a)\nEnd Function\nFunction G(a): G = H(a): End Function"), parse_module("Two", "Function H(a): H = Now: End Function")]
    found = blockers(Project(modules))
    assert found == {"f": [Blocker(2, Reason.CALLS, "G")], "g": [Blocker(4, Reason.CALLS, "H")], "h": [Blocker(1, Reason.CHANGES, "Now")]}


def test_a_name_used_twice_is_blocked():
    modules = [parse_module(name, "\nFunction F(a): F = a: End Function") for name in ("One", "Two")]
    assert blockers(Project(modules)) == {"f": [Blocker(2, Reason.TWICE, "F")]}


def test_every_reason_has_a_sentence_with_the_word():
    for reason in Reason:
        message = Blocker(7, reason, "Foo").message()
        assert "7" in message and "Foo" in message
