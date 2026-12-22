# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs VBA functions in LibreOffice Basic and as translated Python, and compares the answers.

Basic with ``Option VBASupport 1`` is not Excel. The functions here stay away from what it does in
another way than Microsoft documents; the plan lists those cases (docs/calc/vba-functions-to-python-plan.md,
section 9), and test_vba.py has the documented answers.
"""

from __future__ import annotations

import itertools

from plugin.calc.vba_import.parser import parse_module
from plugin.calc.vba_import.scope import Project
from plugin.calc.vba_import.translate import TranslatedFunction, translate
from plugin.scripting import vba
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc

_SOURCE = """
Private Const Floor1 = 0.05
Function Commission(sales, years) As Double
  Select Case sales
    Case Is < 0: Commission = 0
    Case 0 To 999.99: Commission = sales * Floor1
    Case Else: Commission = sales * (0.08 + years / 100)
  End Select
End Function
Function Whole(a As Double, b As Double)
  Whole = (a \\ b) & " " & (a Mod b) & " " & Int(a) & " " & Fix(a) & " " & CInt(a) & " " & Round(a)
End Function
Function Half(a As Double, b As Double) As Single
  Half = a / 3 + b
End Function
Function Initials(name As String, sep As String) As String
  Dim part, i As Integer
  For Each part In Split(name, sep)
    Initials = Initials & UCase(Left(part, 1)) & "."
  Next
  For i = Len(name) To 1 Step -2
    Initials = Initials & Mid(name, i, 1)
  Next
  If InStr(name, "a") > 1 Then Initials = Replace(Initials, ".", "") & InStrRev(name, "a")
End Function
Function Due(d As Date, months As Long)
  Dim e As Date
  e = DateSerial(Year(d), Month(d) + months, 0)
  Due = e - d & ";" & DateDiff("m", d, e) & ";" & Weekday(e, vbMonday)
End Function
Function OptionPrice(price As Double, strike As Double)
  Dim h As Double
  If price <= 0 Or Not Application.IsNumber(strike) Then Exit Function
  h = (Application.WorksheetFunction.Ln(price / strike) + 0.02) / 0.2
  OptionPrice = WorksheetFunction.Max(0, price - strike) & ";" & Round(1000000 * (price * Application.NormSDist(h) - strike * Application.NormSDist(h - 0.2)))
End Function
Function Primes(n As Long, unused)
  Dim sieve() As Boolean, i As Long, k As Long
  If n < 2 Then Exit Function
  ReDim sieve(2 To n)
  For i = 2 To n
    If Not sieve(i) Then
      Primes = Primes + 1
      k = i * i
      Do While k <= n
        sieve(k) = True
        k = k + i
      Loop
    End If
  Next i
End Function
"""
_NUMBERS = (0, 1, 2.5, -7.5, 1234.567)
_CASES = {
    "Commission": (_NUMBERS, (0, 3)),
    "Whole": (_NUMBERS, (2, -3)),
    "Half": (_NUMBERS, _NUMBERS),
    "Initials": (("", "ada lovelace", "a,b", "Mia"), (" ", ",")),
    "Due": ((45351, 45657, 36526), (0, 1, 13, -5)),
    "OptionPrice": ((0, 80, 100.5, 180), (90, 100)),
    "Primes": ((1, 2, 30, 97), (0,)),
}


@native_test
@with_native_doc("calc")
def test_translations_agree_with_basic_uno(ctx, doc):
    answers = translate(Project([parse_module("Module1", _SOURCE)]))
    module = {"vba": vba}
    names = {}
    for name in _CASES:
        answer = answers[name.lower()]
        assert isinstance(answer, TranslatedFunction), answer
        names[name] = answer.name
        exec("import math, statistics\n" + "\n".join((*answer.constants, answer.code)), module)

    library = doc.BasicLibraries.createLibrary("VbaTranslation")
    library.insertByName("Module1", "Option VBASupport 1\n" + _SOURCE)
    differences = []
    try:
        provider = doc.getScriptProvider()
        for name, pools in _CASES.items():
            basic = provider.getScript(f"vnd.sun.star.script:VbaTranslation.Module1.{name}?language=Basic&location=document")
            for args in itertools.product(*pools):
                expected = basic.invoke(args, (), ())[0]
                got = module[names[name]](*args)
                same = got == expected if isinstance(expected, str) else type(got) in (int, float) and abs(float(got) - float(expected or 0)) <= 1e-9 * max(1, abs(float(got)))
                if not same:
                    differences.append((name, args, expected, got))
    finally:
        doc.BasicLibraries.removeLibrary("VbaTranslation")
    assert not differences, differences
