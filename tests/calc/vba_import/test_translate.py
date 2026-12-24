# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the Python that VBA functions become, and for what is refused."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.calc.calc_addin_data import calc_addin_args_from_split, pack_calc_data_for_wire
from plugin.calc.vba_import.kinds import Kind
from plugin.calc.vba_import.parser import parse_module
from plugin.calc.vba_import.scope import Blocker, Project, Reason
from plugin.calc.vba_import.translate import TranslatedFunction, python_name, script, translate
from plugin.framework.uno_bootstrap import register_alias_importer
from plugin.scripting.sandbox_imports import install_alias_authorizer
from tests.scripting.sandbox_support import sandbox_run


def _translate(*modules: str) -> dict[str, TranslatedFunction | Blocker]:
    return translate(Project([parse_module(f"Module{i}", text) for i, text in enumerate(modules)]))


def _script(*modules: str) -> str:
    functions = []
    for answer in _translate(*modules).values():
        assert isinstance(answer, TranslatedFunction), answer
        functions.append(answer)
    return script(functions)


@pytest.fixture(autouse=True)
def _writeragent_imports(alias_import_state):
    """What the worker that runs =PY() does when it starts."""
    install_alias_authorizer()
    register_alias_importer()


def _run(source: str, call: str, *other_modules: str) -> Any:
    """The answer of a =PY() cell with the functions in the workbook's initialization script."""
    outcome = sandbox_run(call, init_script=_script(source, *other_modules), init_session_id="init:vba", init_script_hash=str(hash((source, other_modules))))
    assert outcome["status"] == "ok", outcome
    return outcome["result"]


def test_the_menus_example():
    source = """
Function Commission(sales)
  ' Two rates.
  If sales > 10000 Then
    Commission = sales * 0.08 ' the better one
  Else
    Commission = sales * 0.05
  End If
End Function
"""
    assert _script(source) == '''import writeragent.scripting.vba as vba


def commission(sales):
    # Two rates.
    sales = vba.number(sales)
    if sales > 10000:
        return sales * 0.08  # the better one
    else:
        return sales * 0.05
'''


def test_types_constants_and_a_variable_that_holds_the_answer():
    source = """
Private Const TaxRate = 0.2
Function NetTotal(price As Double, count As Integer, Optional code As String = "A") As Single
  Dim i As Long, str As String, list(1 To 3) As Double
  For i = 1 To count
    If i Mod 2 = 0 Then list(2) = price: Exit For
    NetTotal = NetTotal + price * (1 - TaxRate)
  Next i
  str = Left(code, 1) & i_text(count)
  If str = "A2" Then Exit Function
  NetTotal = NetTotal + list(2)
End Function
Function i_text(n As Integer) As String: i_text = CStr(n): End Function
"""
    assert _script(source) == '''import writeragent.scripting.vba as vba

TAX_RATE = 0.2


def net_total(price, count, code="A"):
    price = vba.number(price)
    count = vba.integer(count)
    code = vba.text(code)
    result = 0
    list_ = vba.array(1, 3, 0)
    for i in range(1, count + 1):
        if i % 2 == 0:
            list_[2] = price
            break
        result = vba.single(result + price * (1 - TAX_RATE))
    str_ = code[:1] + i_text(count)
    if str_ == "A2":
        return result
    result = vba.single(result + list_[2])
    return result


def i_text(n):
    n = vba.integer(n)
    return str(n)
'''


def test_select_and_loops():
    source = """
Function Grade(points As Double, marks As String)
  Dim part
  Select Case points / 10
    Case Is < 0: Grade = "?"
    Case 0 To 4, 5: Grade = "F"
    Case Else
      For Each part In Split(marks, ",")
        If part = "x" Then Grade = "X": Exit Function
      Next
      Do Until Len(marks) > 3
        marks = marks & "."
      Loop
      Grade = marks
  End Select
End Function
"""
    assert _script(source) == '''import writeragent.scripting.vba as vba


def grade(points, marks):
    points = vba.number(points)
    marks = vba.text(marks)
    case = points / 10
    if case < 0:
        return "?"
    elif 0 <= case <= 4 or case == 5:
        return "F"
    else:
        for part in vba.split(marks, ","):
            if part == "x":
                return "X"
        while len(marks) <= 3:
            marks = marks + "."
        return marks
'''


@pytest.mark.parametrize(
    ("body", "call", "expected"),
    [
        # Arguments: what a cell can hold.
        ("Function F(x): F = x * 2: End Function", "[f(None), f('12'), f(True)]", [0, 24, -2]),
        ("Function F(x As String): F = x & 1: End Function", "[f(None), f(2.0), f('a')]", ["1", "21", "a1"]),
        ("Function F(x): If x = \"\" Then F = \"blank\" Else F = x\nEnd Function", "[f(None), f(0), f('a')]", ["blank", 0, "a"]),
        ("Function F(x As Integer): F = x: End Function", "[f(2.5), f(3.5)]", [2, 4]),
        ("Function F(a, b): F = a + b: End Function", "[f(1, 2), f('1', '2'), f('1', 2)]", [3, "12", 3]),
        # 7 + " " is an error, so the + does not make a text of a number.
        ("Function F(a): On Error GoTo 0: F = a + \"x\": End Function", "f('a')", "ax"),
        # Answers: Empty shows as 0, a typed function has its own start value.
        ("Function F(x): If x > 1 Then F = \"big\"\nEnd Function", "[f(2), f(1)]", ["big", 0]),
        ("Function F(x) As String: If x > 1 Then F = \"big\"\nEnd Function", "[f(2), f(1)]", ["big", ""]),
        ("Function F(n As Long)\nDim i\nFor i = 1 To n: F = F & i: Next\nEnd Function", "[f(3), f(0)]", ["123", 0]),
        # Operators
        ("Function F(a As Double, b As Double): F = (a \\ b) & \"/\" & (a Mod b): End Function", "[f(-7, 2), f(7.5, 2)]", ["-3/-1", "4/0"]),
        ("Function F(x As Double): F = -x ^ 2 + 2 ^ 3 ^ 2: End Function", "f(2)", 60),
        ("Function F(x As Boolean, n As Long): F = x * n: End Function", "f(True, 5)", -5),
        ("Function F(a As Single, b As Double) As Boolean: F = a = b: End Function", "f(0.1, 0.1)", True),
        ("Function F(s As Single): F = s & \"\": End Function", "f(0.1)", "0.1"),
        ("Function F(x As Double): F = Not (x > 1 And x < 5) Xor x = 0: End Function", "[f(0), f(1), f(2)]", [False, True, False]),
        ("Function F(s As String): F = s Like \"[A-Z]#*\": End Function", "[f('B12'), f('b12')]", [True, False]),
        # A Single times an Integer is a Single, and times a Long or a Double it is a Double. Excel shows more digits of it.
        ("Function F(a As Single, b As Single): F = -1 * a * b: End Function", "f(0.1, 0.2)", -0.020000001415610313),
        ("Function F(a As Single, n As Long): F = a * n: End Function", "f(0.1, 3)", 0.30000000447034836),
        ("Function F(a As Single, b As Double): F = a * b: End Function", "f(0.1, 3)", 0.30000000447034836),
        ("Function F(a As Single)\nDim n(0) As Integer\nn(0) = 3: F = a * n(0)\nEnd Function", "f(0.1)", 0.30000001192092896),
        ("Function F(a As Single, m As Integer)\nConst K As Integer = 2\nF = a * (m + K)\nEnd Function", "f(0.1, 1)", 0.30000001192092896),
        ("Const K = 3, L As Long = 3\nFunction F(a As Single): F = a * K: End Function\nFunction G(a As Single): G = a * L: End Function", "[f(0.1), g(0.1)]", [0.30000001192092896, 0.30000000447034836]),
        ("Function F(a As Single): F = Abs(a) & \"/\" & a * 2 & \"/\" & 0.1!: End Function", "f(-0.1)", "0.1/-0.2/0.1"),
        ("Function F(a As Single) As Boolean: F = a = 0.1!: End Function", "f(0.1)", True),
        # Loops: limits that are not whole numbers, and steps down.
        ("Function F(n As Double)\nDim i As Integer\nFor i = 0 To n: F = F + 1: Next\nEnd Function", "[f(2.5), f(3.5)]", [3, 5]),
        ("Function F(n As Double)\nFor i = 1 To n: F = F + 1: Next\nEnd Function", "[f(2.9), f(0)]", [2, 0]),
        ("Function F(n As Long)\nFor i = n To 1 Step -2: F = F & i: Next\nEnd Function", "f(5)", "531"),
        ("Function F(n As Long)\nDo: n = n + 2: Loop While n < 5\nF = n\nEnd Function", "[f(1), f(9)]", [5, 11]),
        # Arrays
        ("Function F(n As Long)\nDim a(), b\nReDim a(1 To 2): a(1) = n\nb = a: b(1) = 0\nReDim Preserve a(1 To 3)\nF = a(1) & UBound(a) & UBound(b)\nEnd Function", "f(7)", "732"),
        ("Function F(s As String): F = Split(s, \"-\")(1): End Function", "f('a-b')", "b"),
        # Functions that call each other, and themselves.
        ("Function F(n)\nIf n <= 1 Then F = 1 Else F = n * F(n - 1)\nEnd Function", "f(5)", 120),
        ("Function F(ByVal s As String): F = G(s, 2): End Function\nFunction G(t, Optional n As Long): G = VBA.Right$(t, n): End Function", "[f('abc'), g('abc')]", ["bc", ""]),
        # Elements that are set from other elements of the same array.
        ("Function F(s As String)\nDim a\na = Split(s, \",\")\nt = a(0): a(0) = a(1): a(1) = t\nF = a(0) & a(1)\nEnd Function", "f('x,y')", "yx"),
        ("Function F(n)\nDim a\nReDim a(3)\na(0) = n\nFor i = 1 To 3: a(i) = a(i - 1) * 2: Next\nF = a(3)\nEnd Function", "f(1)", 8),
        # The kind of e changes with that of e: a date minus a number is a date, and minus a date it is not.
        ("Function F(d As Date)\nDim e\ne = 1\nFor i = 1 To 2: e = d - e: Next\nF = e\nEnd Function", "f(45000)", 1),
        # Dates are serial numbers.
        ("Function F(): F = #01/02/2020#: End Function", "f()", 43832),
        ("Function F(d As Date): F = DateSerial(Year(d), Month(d) + 1, 0) - #1/1/2024#: End Function", "f(45337.5)", 59),
        # Text with signs that mean something in Python.
        # Empty: a variable or an answer without a type that was never set is 0 in a sum and in a cell, and "" as text.
        ("Function F(x)\nDim n\nIf x > 0 Then n = 5\nF = \"n=\" & n\nEnd Function", "[f(0), f(1)]", ["n=", "n=5"]),
        ("Function F(x)\nIf x > 0 Then F = \"pos\"\nIf x < 0 Then F = \"\"\nEnd Function", "[f(1), f(0), f(-1)]", ["pos", 0, ""]),
        ("Function F(x)\nIf x > 0 Then F = True\nIf x > 1 Then F = False\nEnd Function", "[f(1), f(0)]", [True, 0]),
        # Two values without a type compare by what they hold: the text 10 is not the number 10.
        ("Function F(s As String, n)\nw = n * 1\nIf Left(s, 2) = w Then F = 1 Else F = 2\nEnd Function", "f('ab', 10)", 2),
        ("Function F(s As String, n)\nw = n * 1\nIf s = w Then F = 1 Else F = 2\nEnd Function", "[f('10', 10), f('10.0', 10)]", [1, 2]),
        ("Function F(x)\nDim v, n As Long\nv = Array(0, 0): v(0) = x * 1.1\nn = v(0)\nF = v(0) & \"/\" & n\nEnd Function", "f(3)", "3.3/3"),
        ("Function F(b As Boolean)\nFor i = 1 To IIf(b, 5, 10): F = F + 1: Next\nEnd Function", "[f(True), f(False)]", [5, 10]),
        ("Function F(s, n)\nSelect Case UCase(s)\nCase \"A\"\nSelect Case n + 1\nCase 2: F = \"a2\"\nCase Else: F = \"a\"\nEnd Select\nCase \"B\": F = \"b\"\nEnd Select\nEnd Function", "[f('a', 1), f('a', 2), f('b', 1), f('c', 1)]", ["a2", "a", "b", 0]),
        ("Function F(x)\ntaxRate = Tax_Rate(x)\nF = taxRate\nEnd Function\nFunction Tax_Rate(x): Tax_Rate = x * 2: End Function", "f(3)", 6),
        ("Function F(s As String) As String\nFor i = Len(s) To 1 Step -1: F = F & Mid(s, i, 1): Next\nEnd Function", "f('abc')", "cba"),
        ("Function F(s): F = \"a\\n\"\"\" & s & vbLf & Chr(9): End Function", "f('{}')", 'a\\n"{}\n\t'),
        ("Function F() As Single: F = 16777217: End Function", "f()", 16777216),
        ("Function F(): F = 16777217!: End Function", "f()", 16777216),
        ("Function F(n)\na = Array(n): b = IIf(True, a, a): b(0) = 0: F = a(0) * 1\nEnd Function", "f(7)", 7),
        # Excel's worksheet functions
        ("Function F(u, x, v): h = Application.Ln(u / x) / v: F = Round(1000000 * WorksheetFunction.NormSDist(h) * Application.Max(0, u - x, -1)): End Function", "f(110, 100, 0.2)", 6831590),
        ("Function F(x): F = Application.WorksheetFunction.IsNumber(x): End Function", "[f(2), f(0.5), f('2'), f(None)]", [True, True, False, False]),
        ("Function F(a As Double): F = G(a > 1): End Function\nFunction G(x): G = Application.IsNumber(x): End Function", "f(2)", False),
        ("Function F(s As String): F = Right(\"{0}{all}\", 2) & Right(s, 1): End Function", "f('{0}')", "l}}"),
        ("Function Max(x): Max = Application.Max(x * 2, 1): End Function", "[max_(3), max_(0)]", [6, 1]),
        ("Const MinFee = 5\nFunction F(x): F = Application.Max(x * 0.1, MinFee): End Function", "[f(10), f(100)]", [5, 10]),
        ("Function F(r As Range) As Double: For Each c In r: If Application.IsNumber(c) Then F = Application.Max(F, c.Value * 1)\nNext: End Function", "f(vba.Range([[3, 'a'], [None, 9]]))", 9),
        # The first test that holds ends it, so the later ones are not calculated.
        ("Function F(x As Double): Select Case x\nCase 0, 1 / x: F = 1\nCase Else: F = 2\nEnd Select\nEnd Function", "[f(0), f(1), f(2)]", [1, 1, 2]),
        ("Function F(x As Double): Select Case x\nCase Is <= 0, 1, 4 / x: F = 1\nCase Else: F = 2\nEnd Select\nEnd Function", "[f(0), f(1), f(2), f(3)]", [1, 1, 1, 2]),
        ("Function F(x As Double, s As String): Select Case x\nCase 0, -s: F = 1\nEnd Select\nEnd Function", "[f(0, 'bad'), f(-2, '2')]", [1, 1]),
        ("Function F(x As Long): Select Case x\nCase 0, G(x): F = 1\nCase 3, -4, 5 To 6, 8, 9: F = 2\nEnd Select\nEnd Function\nFunction G(x As Long): G = 2 / x: End Function", "[f(n) for n in (0, 1, -4, 5, 9, 7)]", [1, 0, 2, 2, 2, 0]),
        ("Function F(x, y)\nSelect Case x + 1\nCase 1\nSelect Case y\nCase 1: F = 10\nCase Else: F = 20\nEnd Select\nCase 2: F = 30\nEnd Select\nEnd Function", "f(1, 5)", 30),
    ],
)
def test_answers_in_the_sandbox(body, call, expected):
    assert _run(body, call) == expected


@pytest.mark.parametrize(
    ("body", "word"),
    [
        ("Function F(x): F = Format(x, \"0.00\"): End Function", "Format()"),
        ("Function F(x): F = Round(x, 2): End Function", "Round()"),
        # Excel skips a cell that is blank or has a text.
        ("Function F(x): F = Application.Max(x, -1): End Function", "Max(x)"),
        ("Function F(r As Range): F = Application.Max(r, -1): End Function", "Max(r)"),
        ("Function F(r As Range): F = Application.Max(r(1, 2), -1): End Function", "Max(r)"),
        ("Function F(n As Long): For i = 1 To n: F = Application.Max(F, -i): Next\nEnd Function", "Max(F)"),
        ("Function F(x): F = Application.Max(x): End Function", "Application.Max()"),
        ("Function F(x As Long): F = x And 1: End Function", "And"),
        ("Function F(x As Long): F = Not x: End Function", "Not"),
        ("Function F(d As Date): F = \"Due \" & d: End Function", "d as text"),
        ("Function F(x As Currency): F = x: End Function", "x As Currency"),
        ("Function F(r As Range): r(1).Value = 2: End Function", "r.Value"),
        ("Function F(r As Range): F = r.Rows(1).Cells(1): End Function", "Cells"),
        ("Function F(r As Range): F = r.Cells(1, \"B\"): End Function", "r()"),
        ("Function F(r As Range): F = UBound(r) + r(1): End Function", "r"),
        ("Function F(Optional r As Range): F = r(1): End Function", "Optional r"),
        ("Function F(x): F = G(x * 2): End Function\nFunction G(r As Range) As Double: G = r(1): End Function", "x as a range"),
        ("Function F(ParamArray a()): F = a(0): End Function", "a()"),
        ("Function F(Optional a): F = 1: End Function", "Optional a"),
        ("Function F(s As String): Mid(s, 1, 1) = \"x\": F = s: End Function", "Mid statement"),
        ("Function F(x): On Error GoTo Bad: F = 1 / x\nExit Function\nBad: F = 0\nEnd Function", "On Error GoTo"),
        ("Function F(n As Long)\nDim i\nFor i = 1 To n: Next\nF = i\nEnd Function", "i after its loop"),
        ("Function F(n As Long)\nDim i\nFor i = 1 To n: i = i + 1: Next\nEnd Function", "i changes inside its loop"),
        ("Function F(n As Long)\nDim i\nFor i = 0 To 1 Step 0.1: F = F + i: Next\nEnd Function", "Step"),
        ("Function F(n As Long)\nDo While n > 0\nFor i = 1 To 3: Exit Do: Next\nLoop\nEnd Function", "Exit Do from an inner loop"),
        # Exit Do does not leave While … Wend but the Do around it.
        ("Function F(n As Long)\nDo While n < 3\nn = n + 1\nWhile n < 9\nIf n = 2 Then Exit Do\nn = n + 1\nWend\nLoop\nF = n\nEnd Function", "Exit Do from an inner loop"),
        ("Function F(n As Long)\nDim a(1, 2)\nF = a(0, 0)\nEnd Function", "a(…, …)"),
        ("Function F(n As Long): F = Array(n, 2): End Function", "Array"),
        ("Function F(n As Long): F = &HFFFF: End Function", "&HFFFF"),
        ("Function F(n As Long): F = #May 5, 2024#: End Function", "#May 5, 2024#"),
        ("Function F(n As Long): F = #13/5/2024#: End Function", "#13/5/2024#"),
        ("Function F(d As Date): F = G(d): End Function\nFunction G(x): G = \"Due \" & x: End Function", "d for G"),
        ("Function F(d As Date): F = G(d + 1): End Function\nFunction G(s As String): G = s: End Function", "d for G"),
        ("Function F(s As Single): F = G(s): End Function\nFunction G(x): G = x / 3: End Function", "s for G"),
        ("Function F(n As Long): F = Len(n): End Function", "Len of a number or a logical value"),
        ("Function F(b As Boolean): F = Len(b): End Function", "Len of a number or a logical value"),
        ("Function F(d As Date): F = \"Day \" & Int(d): End Function", "Int() as text"),
        ("Function F(d As Date, x): F = \"Day \" & IIf(x > 1, d, 0): End Function", "IIf() as text"),
        ("Function F(s As Single, x)\nv = 1\nIf x > 1 Then v = s\nF = v & \"\"\nEnd Function", "v as text"),
        ("Function F(d As Date, x)\nv = d\nIf x > 1 Then v = \"1\"\nF = Int(v) & \"\"\nEnd Function", "Int() as text"),
        ("Function F(d As Date, x)\nv = d\nIf x > 1 Then v = \"1\"\nF = (v + 1) & \"\"\nEnd Function", "v as text"),
        ("Function F(d As Date): F = Join(Array(d, \"x\"), \",\"): End Function", "d in an array"),
        ("Function F(s As Single)\nDim a(1)\na(0) = s: F = a(0) & \"\"\nEnd Function", "s in an array"),
        ("Function F(d As Date)\na = Array(d): a(0) = \"x\": F = a(0) & \"\"\nEnd Function", "Array() in a"),
        ("Function F(x): F = IsNumeric(Array(1)): End Function", "IsNumeric(Array())"),
        ("Function F(x): If x = True Then F = 1\nEnd Function", "x = True"),
        ("Function F(n As Long): For F = 1 To n: Next\nEnd Function", "f after its loop"),
        ("Function F(r As Range): For Each F In r: Next\nEnd Function", "f after its loop"),
        ("Function F(x): F = IsEmpty(x): End Function", "Isempty()"),
        # An array: For Each goes down its columns.
        ("Function F(r As Range): F = r.Count + G(r.Value): End Function\nFunction G(v) As Double: For Each c In v: G = c: Next\nEnd Function", "r as a range"),
        ("Function F(r As Range): F = G(r) + r(1): End Function\nFunction G(x): x = x + 1: G = x: End Function", "G, which changes x"),
        ("Function F(n As Long)\nDim i As String\nFor i = 1 To n: Next\nEnd Function", "For i"),
        ("Function F(x): Exit Sub: End Function", "Exit Sub"),
        ("DefInt A-N\nFunction F(x): i = x: F = i: End Function", "DefInt"),
        ("Function F(d As Date): F = IsNumeric(d): End Function", "IsNumeric(d)"),
        ("Function F(n As Long) As Long: F = n: m = G(F): End Function\nFunction G(x As Long) As Long: x = x + 1: G = x: End Function", "G, which changes x"),
        ("Function F(x)\nConst TaxRate = 1, Tax_Rate = 2\nF = x * TaxRate * Tax_Rate\nEnd Function", "two constants TAX_RATE"),
        ("Const TaxRate = 1, Tax_Rate = 2\nFunction F(x): F = x * TaxRate * Tax_Rate: End Function", "two constants TAX_RATE"),
        ("Function F(x): Set F = x: End Function", "Set"),
    ],
)
def test_refused(body, word):
    answer = _translate(body)["f"]
    assert isinstance(answer, Blocker) and answer.word == word, answer


def test_a_function_that_changes_its_callers_variable_is_not_called():
    source = "Function F(n As Long)\nDim m As Long\nm = n\nF = G(m) + m\nEnd Function\nFunction G({} x As Long)\nx = x + 1\nG = x\nEnd Function"
    refused = _translate(source.format("ByRef"))
    assert isinstance(refused["f"], Blocker) and refused["f"].word == "G, which changes x"
    assert isinstance(refused["g"], TranslatedFunction)
    assert _run(source.format("ByVal"), "f(5)") == 11


@pytest.mark.parametrize("argument", ["m", "a(0)"])
def test_an_array_element_is_a_variable_too(argument):
    source = f"Function F(n As Long)\nDim m As Long, a(1) As Long\nF = G({argument})\nEnd Function\nFunction G(x As Long)\nx = x + 1\nG = x\nEnd Function"
    refused = _translate(source)["f"]
    assert isinstance(refused, Blocker) and refused.word == "G, which changes x"


@pytest.mark.parametrize("body", ["If x > 1 Then G = \"s\"", "G = x", "Dim v\nIf x > 1 Then v = 1\nIf v = \"\" Then Exit Function\nG = v"])
def test_a_function_that_can_answer_empty_is_not_called(body):
    """A cell shows 0 for Empty, and ``"item" & G(1)`` in VBA adds nothing."""
    answers = _translate(f"Function F(x): F = \"item\" & G(x): End Function\nFunction G(x)\n{body}\nEnd Function")
    assert isinstance(answers["g"], TranslatedFunction)
    assert isinstance(answers["f"], Blocker) and answers["f"].word == "G, which can end without an answer"


def test_numbers_without_a_type_refuse_text_when_they_are_compared():
    """VBA would put the text 5 above any number there."""
    source = "Function F(x, a, b)\ntotal = a * b\nF = x > total\nEnd Function\nFunction G(a, b)\nG = a = b\nn = a - b\nEnd Function"
    for call in ("f('5', 10, 2)", "g('5', 5)", "g(5, '5')"):
        assert sandbox_run(call, init_script=_script(source), init_session_id="init:vba", init_script_hash="1")["status"] == "error"


def test_refusals_reach_the_functions_that_call():
    answers = _translate("Function F(x): F = G(x): End Function\nFunction G(x) As Double: G = H(x): End Function", "Function H(x) As Double: H = Hex(x): End Function")
    assert [answer.word for answer in answers.values() if isinstance(answer, Blocker)] == ["G", "H", "Hex()"]


def test_what_stops_a_function_before_it_is_translated():
    for body, word in (("Debug.Print Bump(x)", "Debug.Print"), ("On Error GoTo 1\nF = 1 / x\nExit Function\n1: F = 2", "On Error GoTo"), ("F = VBA.Abs(x)", "VBA.Abs"), ("F = VBA.Left$(x, 1)", "VBA.Left$")):
        answer = _translate(f"Function F(x)\n{body}\nEnd Function\nFunction Abs(x): Abs = x * 2: End Function\nFunction Left(x, n): Left = n: End Function")["f"]
        assert isinstance(answer, Blocker) and answer.word == word, answer


def test_a_private_constant_is_not_seen_by_other_modules():
    answer = _translate("Function F(x): F = x * Rate: End Function", "Private Const Rate = 5", "Const Rate = 6", "Public Const Rate = 10")["f"]
    assert isinstance(answer, TranslatedFunction) and answer.constants == ("RATE = 10",)


def test_the_value_of_a_constant_uses_the_names_of_its_own_module():
    one = "Const RATE = 2\nConst TOP = RATE * 2\nFunction F(rate): F = TOP + rate: End Function\n"
    assert _run(one, "f(1)") == 5
    two = "Private Const RATE = 3\nPublic Const LIMIT = RATE * 10\n"
    answers = _translate("Private Const RATE = 2\nFunction F(x): F = x + LIMIT: End Function\nFunction G(x): G = x + LIMIT + RATE: End Function", two)
    assert isinstance(answers["f"], TranslatedFunction) and answers["f"].constants == ("RATE = 3", "LIMIT = RATE * 10")
    assert isinstance(answers["g"], Blocker) and answers["g"].word == "two constants rate"


def test_option_compare_text_and_option_base_are_refused():
    for option, body in (("Option Compare Text", "F = 1"), ("Option Base 1", "Dim a(3)\nF = a(1)")):
        answer = _translate(f"{option}\nFunction F(x)\n{body}\nEnd Function")["f"]
        assert isinstance(answer, Blocker) and answer.word == option.removesuffix(" 1")


@pytest.mark.parametrize(
    ("name", "expected"),
    [("TaxBand", "tax_band"), ("TAXBAND", "taxband"), ("HTMLText", "html_text"), ("Col2Row", "col2_row"), ("Lambda", "lambda_"), ("Calc", "calc_"), ("Random", "random_"), ("Data", "data_"), ("Len2", "len2")],
)
def test_python_name(name, expected):
    assert python_name(name) == expected


def test_two_different_things_with_one_python_name():
    one = "Const RATE = 2\nFunction TaxBand(x)\nTaxBand = x * RATE\nEnd Function\n"
    two = "Private Const RATE = 3\nFunction Fee(x)\nFee = x * RATE\nEnd Function\nFunction Tax_Band(x)\nTax_Band = -x\nEnd Function\n"
    answers = _translate(one, two)
    assert isinstance(answers["taxband"], TranslatedFunction)
    assert answers["fee"] == Blocker(2, Reason.TWICE, "RATE")
    assert answers["tax_band"] == Blocker(5, Reason.TWICE, "tax_band")
    # The same constant in both modules is no problem.
    assert isinstance(_translate(one, two.replace("3", "2"))["fee"], TranslatedFunction)


def test_the_line_of_a_refusal_is_that_of_the_condition():
    answer = translate(Project([parse_module("M", 'Function F(a)\nIf a = 1 Then\nF = 1\nElseIf Format(a, "0") = "2" Then\nF = 2\nEnd If\nEnd Function')]))["f"]
    assert answer == Blocker(4, Reason.NOT_YET, "Format()")


def test_range_arguments():
    """The many ways to read a cell become one, and a parameter for one cell is an ordinary value."""
    source = """
Function LastPrice(prices As Range, day As Date, label As Range)
  Dim i As Long
  For i = 1 To prices.Rows.Count
    If prices.Cells(i, 1).Value <= day And Not IsEmpty(prices(i, 2)) Then LastPrice = prices.Item(i, 2) * 1
  Next i
  If label.Value = "" Then LastPrice = 0
End Function
Function Total(r) As Double
  Dim c As Range
  Total = 0
  For Each c In r.Cells
    Total = Total + c.Value
  Next
End Function
Function Second(r As Range) As Long: Second = IIf(Not IsEmpty(r(IIf(IsEmpty(r(1)), 2, 3))), 1, 0): End Function
Function Share(x As Object): Share = x(1) / Total(x): End Function
"""
    assert _script(source).partition("\n\n\n")[2] == '''def last_price(prices, day, label):
    prices = vba.cells(prices)
    day = vba.date(day)
    label = vba.value(label)
    result = 0
    for i in range(1, prices.rows + 1):
        if vba.compare(prices.cell(i, 1), day) <= 0 and prices.cell(i, 2) is not None:
            result = vba.number(prices.cell(i, 2)) * 1
    if label in (None, ""):
        result = 0
    return result


def total(r):
    r = vba.cells(r)
    result = 0
    for c in r:
        result = result + vba.number(c)
    return result


def second(r):
    r = vba.cells(r)
    return 1 if r.cell(2 if r.cell(1) is None else 3) is not None else 0


def share(x):
    x = vba.cells(x)
    return vba.number(x.cell(1)) / total(x)
'''


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("For Each c In r: F = F + c * 2: Next", Kind.NUMBER_RANGE),
        ("F = r(1) & \"\"", Kind.RANGE),
        ("n = r(1): F = \"No. \" & n", Kind.RANGE),
        ("For Each c In r: If IsNumeric(c) Then F = F + 1\nNext", Kind.RANGE),
        ("If r(1) = \"x\" Then F = r(2)", Kind.RANGE),
        ("If r(1) = 2 Then F = \"x\" Else F = Year(r(2))", Kind.NUMBER_RANGE),
        ("For Each c In r: F = F + Len(H(c)): Next", Kind.RANGE),
        ("F = Len(G(r))", Kind.RANGE),
    ],
)
def test_where_a_date_in_a_range_matters(body, expected):
    """VBA writes a date as text in its own form, and IsNumeric is false for it."""
    others = "\nFunction H(y): H = y & \"!\": End Function\nFunction G(s): G = \"Due \" & s(1): End Function"
    answer = _translate(f"Function F(r As Range)\n{body}\nEnd Function{others}")["f"]
    assert isinstance(answer, TranslatedFunction) and answer.arguments == (expected,)


_SUM = "For Each c In r: F = F + c.Value: Next"
_BLANKS = "For Each c In r: If IsEmpty(c) Then F = F + 1\nNext"


def _run_on_range(body: str, cells: list[list[Any]]) -> dict[str, Any]:
    """The outcome of ``=PY("f(data)"; range)``, with the cells packed as Calc's add-in packs them."""
    source = f"Function F(r As Range)\n{body}\nEnd Function"
    data = pack_calc_data_for_wire(calc_addin_args_from_split([tuple(map(tuple, cells))]))
    return sandbox_run("f(data)", data=data, init_script=_script(source), init_session_id="init:vba", init_script_hash=str(hash(source)))


@pytest.mark.parametrize("rows", [99, 100, 250])
@pytest.mark.parametrize(("body", "expected"), [(_SUM, lambda rows: rows - 2), (_BLANKS, lambda rows: 2)])
def test_blank_cells_in_a_range_of_any_size(body, expected, rows):
    """From 100 cells on, a range of numbers travels as one block of floats, and a blank in it is a NaN."""
    outcome = _run_on_range(body, [[None], *[[1.0]] * (rows - 2), [None]])
    assert outcome["status"] == "ok", outcome
    assert outcome["result"] == expected(rows)


def test_a_large_range_of_several_columns_and_a_blank_one():
    block = [[0.5] * 10 for _ in range(10)]
    block[4][7] = None
    assert _run_on_range(_SUM, block)["result"] == 49.5
    assert _run_on_range(_BLANKS, [[None]] * 120)["result"] == 120
    # Reading one cell: r(1) is blank, r(2) is not.
    assert _run_on_range("If IsEmpty(r(1)) Then F = r(2).Value", [[None], *[[7.0]] * 119])["result"] == 7


@pytest.mark.parametrize("rows", [5, 150])
def test_an_error_cell_in_a_range_is_still_an_error(rows):
    """Where Calc lets Python run at all, an error cell in a range arrives as its text."""
    assert _run_on_range(_SUM, [*[[1.0]] * (rows - 1), ["#DIV/0!"]])["status"] == "error"


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        # A function that only asks whether its argument is blank says nothing about what the argument is.
        ("Function Markup(price)\nIf IsBlank(price) Then\nMarkup = \"n/a\"\nElse\nMarkup = price * 1.5\nEnd If\nEnd Function\nFunction IsBlank(v): IsBlank = (v = \"\"): End Function", "[markup(None), markup(2), markup('2')]", ["n/a", 3, 3]),
        ("Function F(x)\nSelect Case x\nCase \"\": F = \"blank\"\nCase 0: F = \"zero\"\nCase Else: F = x * 2\nEnd Select\nEnd Function", "[f(None), f(0), f(4)]", ["blank", "zero", 8]),
        ("Function Rate(code)\nSelect Case code\nCase \"A\": Rate = 0.1\nCase \"B\": Rate = 0.2\nCase 1: Rate = 0.3\nCase Else: Rate = code * 0.01\nEnd Select\nEnd Function", "[rate('A'), rate('B'), rate(1), rate(50)]", [0.1, 0.2, 0.3, 0.5]),
        # A parameter that the loop uses as its variable holds the parts, which are text.
        ("Function F(s As String, part)\nFor Each part In Split(s, \",\")\nF = F & part * 2 & \";\"\nNext\nEnd Function", "f('3,4', 0)", "6;8;"),
        ("Function F(s As String, part)\nFor Each part In Split(s, \",\")\nF = F + part * 2\nNext\nEnd Function", "f('3,4', 0)", 14),
    ],
)
def test_an_argument_is_not_made_a_number_too_early(source, call, expected):
    assert _run(source, call) == expected


def test_an_argument_that_is_only_calculated_with_still_becomes_a_number_once():
    assert "    x = vba.number(x)\n" in _script("Function F(x)\nSelect Case x\nCase 1: F = 10\nCase 2, 3: F = 20\nCase Else: F = x * 2\nEnd Select\nEnd Function")
    assert "    price = vba.number(price)\n" in _script("Function Net(price): Net = Fee(price) + price * 2: End Function\nFunction Fee(p): Fee = p * 0.1: End Function")


_DIGITS = "For i = 1 To Len(s)\nc = Mid(s, i, 1)\nIf c Like \"#\" Then t = t & c\nNext\n"
_SUM_UP = "Function Total(n As Long)\nFor i = 1 To n: t = t + i: Next\nTotal = t\nEnd Function\n"


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        # The digits in a text, as a number: 0 when there are none.
        (f"Function F(s As String) As Double\n{_DIGITS}F = t\nEnd Function", "[f('a1b2'), f('abc')]", [12, 0]),
        (f"Function F(s As String)\n{_DIGITS}F = t * 2\nEnd Function", "[f('a1b2'), f('abc')]", [24, 0]),
        # Empty shows as 0 in the cell, also when it comes from a variable.
        ("Function F(x)\nDim m\nIf x > 1 Then m = \"big\"\nF = m\nEnd Function", "[f(0), f(2)]", [0, "big"]),
        # A copy of an Empty variable is Empty.
        ("Function F(x)\nDim m\nIf x > 1 Then m = 5\ny = m\nF = \"n\" & y\nEnd Function", "[f(0), f(2)]", ["n", "n5"]),
    ],
)
def test_a_variable_that_is_never_set_stays_empty(source, call, expected):
    assert _run(source, call) == expected


def test_an_answer_that_may_be_empty_is_not_written_as_text():
    """VBA gives "Total: " for n = 0, and the Python function has already made it 0. Calculating with it is fine."""
    answer = _translate(_SUM_UP + "Function F(n As Long): F = \"Total: \" & Total(n): End Function")["f"]
    assert isinstance(answer, Blocker) and answer.word == "Total, which can end without an answer"
    assert _run(_SUM_UP + "Function F(n As Long): F = Total(n) * 2: End Function", "[f(2), f(0)]") == [6, 0]


def test_code_that_does_not_need_empty_stays_plain():
    assert "    t = 0\n" in _script(_SUM_UP)
    assert "    t = \"\"\n" in _script(f"Function F(s As String)\n{_DIGITS}F = \"<\" & t & \">\"\nEnd Function")


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        ("Function F(s As String)\nv = Split(s, \",\")\nFor i = 0 To UBound(v): v(i) = Val(v(i)): Next\nm = v(0)\nFor i = 1 To UBound(v)\nIf v(i) > m Then m = v(i)\nNext\nF = m\nEnd Function", "f('9,10')", "9"),
        ("Function F(s As String)\nDim v\nv = Split(s, \",\")\nv(0) = Val(v(0)) + 1\nF = v(0) + v(1)\nEnd Function", "f('1,2')", "22"),
        ("Function F(s As String)\nv = Split(s, \",\")\nw = v\nw(0) = 7\nF = w(0) + w(1)\nEnd Function", "f('1,2')", "72"),
        # An array that Array gives, or that can come from both, holds any value.
        ("Function F(n)\nv = Array(1, 2)\nv(0) = n * 1\nF = v(0) + v(1)\nEnd Function", "f(7)", 9),
        ("Function F(s As String, n)\nv = Array(1, 2)\nIf n > 1 Then v = Split(s, \",\")\nv(0) = 7\nF = v(0) & v(1)\nEnd Function", "[f('1,2', 1), f('1,3', 2)]", ["72", "73"]),
    ],
)
def test_the_elements_that_split_gives_stay_text(source, call, expected):
    """``Split`` gives an array of String, so ``v(0) = 5`` stores "5"."""
    assert _run(source, call) == expected


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        # Comparing a text-or-Empty variable with a typed number converts it to a number, also via Select Case or a copy.
        (f"Function F(s As String)\n{_DIGITS}If t = \"\" Then\nF = \"none\"\nElseIf t > 5 Then\nF = \"big\"\nElse\nF = \"small\"\nEnd If\nEnd Function", "[f('a12'), f('a1'), f('abc')]", ["big", "small", "none"]),
        (f"Function F(s As String)\n{_DIGITS}Select Case t\nCase 12: F = \"twelve\"\nCase Else: F = \"other\"\nEnd Select\nEnd Function", "[f('a12'), f('a1'), f('abc')]", ["twelve", "other", "other"]),
        (f"Function F(s As String, lim As Double)\n{_DIGITS}If t > lim Then F = \"big\" Else F = \"small\"\nEnd Function", "[f('a12', 5), f('a1', 5), f('abc', 5)]", ["big", "small", "small"]),
        (f"Function F(s As String)\n{_DIGITS}y = t\nIf y > 5 Then F = \"big\" Else F = \"small\"\nEnd Function", "[f('a12'), f('a1'), f('abc')]", ["big", "small", "small"]),
        # Text bounds on a text-or-Empty Select Case subject still work.
        (f"Function F(s As String)\n{_DIGITS}Select Case t\nCase \"1\" To \"3\": F = \"low\"\nCase Else: F = t\nEnd Select\nEnd Function", "[f('a2'), f('a7'), f('abc')]", ["low", "7", 0]),
        # Numeric range bounds on an ANY argument (after an IsBlank guard) still work.
        ("Function Grade(score)\nIf IsBlank(score) Then\nGrade = \"\"\nElse\nSelect Case score\nCase 0 To 59: Grade = \"F\"\nCase 60 To 100: Grade = \"P\"\nEnd Select\nEnd If\nEnd Function\nFunction IsBlank(v): IsBlank = (v = \"\"): End Function", "[grade(None), grade(30), grade(70)]", ["", "F", "P"]),
        # Calculating with a function that can end without an answer is still translated.
        (f"Function Digits(s As String)\n{_DIGITS}Digits = t\nEnd Function\nFunction G(s As String): G = Digits(s) * 2: End Function", "[g('a12'), g('abc')]", [24, 0]),
        ("Function IsBlank(v): IsBlank = (v = \"\"): End Function\nFunction Pos(v)\nIf IsBlank(v) Then\nPos = 0\nElseIf v < 0 Then\nPos = v * -1\nElse\nPos = v\nEnd If\nEnd Function\nFunction G(v As Double): G = Pos(v) + 1: End Function", "[g(3), g(-3)]", [4, 4]),
    ],
)
def test_text_or_empty_comparisons_ranges_and_numeric_calls(source, call, expected):
    assert _run(source, call) == expected


@pytest.mark.parametrize(
    ("source", "target", "word"),
    [
        # A text-or-Empty callee cannot be tested for blank in a caller once its answer became 0.
        (f"Function Digits(s As String)\n{_DIGITS}Digits = t\nEnd Function\nFunction G(s As String)\nIf Digits(s) = \"\" Then G = \"none\" Else G = \"some\"\nEnd Function", "g", "Digits, which can end without an answer"),
        # A zero-for-empty answer cannot be passed to a parameter that uses it as text or Variant.
        (_SUM_UP + "Function Show(x): Show = \"n\" & x: End Function\nFunction F(n As Long): F = Show(Total(n)): End Function", "f", "Total, which can end without an answer"),
        # Dates and Singles stay refused as text even when unset Empty widens the variable.
        ("Function F(x)\nDim m\nIf x > 1 Then m = DateSerial(2024, 1, 1)\ny = m\nF = \"n\" & y\nEnd Function", "f", "y as text"),
        ("Function F(x)\nDim m\nIf x > 1 Then m = CSng(0.1)\ny = m\nF = \"n\" & y\nEnd Function", "f", "y as text"),
        ("Function F(x)\nDim m\nIf x > 1 Then m = DateSerial(2024, 1, 1)\nF = \"n\" & m\nEnd Function", "f", "m as text"),
        # Comparing a text-or-Empty variable with a Date stays refused.
        (f"Function F(s As String)\n{_DIGITS}If t > DateSerial(2024, 1, 1) Then F = 1\nEnd Function", "f", ">"),
        # Select Case on a possibly-Empty callee with a text case stays refused.
        (_SUM_UP + 'Function F(n As Long)\nSelect Case Total(n)\nCase "": F = "none"\nCase Else: F = "some"\nEnd Select\nEnd Function', "f", "Total, which can end without an answer"),
        (_SUM_UP + 'Function F(n As Long)\nSelect Case IIf(n > 5, 1, Total(n))\nCase "0": F = "none"\nCase Else: F = "some"\nEnd Select\nEnd Function', "f", "Total, which can end without an answer"),
    ],
)
def test_empty_edge_cases_stay_refused(source, target, word):
    answer = _translate(source)[target]
    assert isinstance(answer, Blocker) and answer.word == word, answer


def test_text_or_empty_does_not_widen_other_argument_kinds():
    flags = _translate("Function Flags(r As Range)\nFor Each c In r\nIf c > 5 Then t = t & \"x\" Else t = t & \"-\"\nNext\nFlags = t\nEnd Function")["flags"]
    assert isinstance(flags, TranslatedFunction) and flags.arguments == (Kind.NUMBER_RANGE,)
    digits_times = _translate(f"Function F(s As String, x)\n{_DIGITS}F = t * x\nEnd Function")["f"]
    assert isinstance(digits_times, TranslatedFunction) and digits_times.arguments == (Kind.TEXT, Kind.NUMBER)


_DIGITS_FN = f"Function Digits(s As String)\n{_DIGITS}Digits = t\nEnd Function\n"
_MAYBE_THREE = "Function K(n As Long)\nIf n > 0 Then K = 3\nEnd Function\n"


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        (_DIGITS_FN + "Function G(s As String): G = CLng(Digits(s)): End Function", "[g('a65'), g('abc')]", [65, 0]),
        (_DIGITS_FN + "Function G(s As String): G = Digits(s) Mod 5: End Function", "[g('a65'), g('a67'), g('abc')]", [0, 2, 0]),
        (_DIGITS_FN + "Function G(s As String, n As Long): G = Digits(s) ^ n: End Function", "[g('a65', 1), g('abc', 0)]", [65, 1]),
        (_DIGITS_FN + "Function G(s As String): G = CBool(Digits(s)): End Function", "[g('a65'), g('abc')]", [True, False]),
        (_DIGITS_FN + "Function G(s As String)\nIf Digits(s) Then G = 1 Else G = 2\nEnd Function", "[g('a65'), g('abc')]", [1, 2]),
        (_DIGITS_FN + "Function H(s As String) As Long: H = Digits(s): End Function", "[h('a12'), h('abc')]", [12, 0]),
        ("Function K(): If False Then K = 3\nEnd Function\nFunction G(): G = K * 2: End Function", "g()", 0),
        (_DIGITS_FN + "Function G(s As String): G = Digits(s) + 1: End Function", "[g('a12'), g('abc')]", [13, 1]),
        (_SUM_UP + "Function F(n As Long): F = Application.Max(Total(n), 5): End Function", "[f(4), f(0)]", [10, 5]),
        (_SUM_UP + 'Function F(n As Long)\nSelect Case Total(n)\nCase 0: F = "none"\nCase Else: F = "some"\nEnd Select\nEnd Function', "[f(0), f(2)]", ["none", "some"]),
        (_SUM_UP + "Function F(n As Long)\nFor i = Total(n) To 3\nF = F & i\nNext\nEnd Function", "f(0)", "0123"),
        (_SUM_UP + "Function F(n As Long, b As Boolean): F = Total(n) + b: End Function", "[f(0, True), f(2, False)]", [-1, 3]),
    ],
)
def test_calculating_with_a_possibly_empty_callee(source, call, expected):
    assert _run(source, call) == expected


@pytest.mark.parametrize(
    ("body", "word"),
    [
        (_MAYBE_THREE + "Function F(n As Long, s As String): F = K(n) + s: End Function", "K, which can end without an answer"),
        (_MAYBE_THREE + "Function F(n As Long): F = K(n) + \"5\": End Function", "K, which can end without an answer"),
        (_MAYBE_THREE + "Function F(n As Long): F = Application.Max(K(n), -5): End Function", "K, which can end without an answer"),
        (_SUM_UP + 'Function F(n As Long): F = Total(n) + "5": End Function', "Total, which can end without an answer"),
        (_SUM_UP + 'Function F(n As Long): F = "5" + Total(n): End Function', "Total, which can end without an answer"),
        (_SUM_UP + 'Function F(n As Long)\nx = Total(n)\nF = x + "5"\nEnd Function', "Total, which can end without an answer"),
        (_SUM_UP + "Function F(n As Long, r As Range): F = Total(n) + r(1): End Function", "Total, which can end without an answer"),
        (_SUM_UP + 'Function F(n As Long, b As Boolean): F = IIf(b, "a", Total(n)) + "5": End Function', "Total, which can end without an answer"),
    ],
)
def test_non_numeric_plus_and_max_with_possibly_empty_callee_stay_refused(body, word):
    answer = _translate(body)["f"]
    assert isinstance(answer, Blocker) and answer.word == word, answer


_MAYBE_TRUE = "Function Found(n As Long)\nIf n > 0 Then Found = True\nEnd Function\n"
_DATE_DIGITS_FN = "Function DateDigits(s As String)\nFor i = 1 To Len(s)\nc = Mid(s, i, 1)\nIf c Like \"#\" Or c = \"-\" Then t = t & c\nNext\nDateDigits = t\nEnd Function\n"


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        (_DIGITS_FN + "Function F(s As String)\nDim i As Long\nFor i = 1 To Digits(s)\nF = F + i\nNext\nEnd Function", "[f('a3'), f('a')]", [6, 0]),
        (_DATE_DIGITS_FN + "Function F(s As String): F = Year(DateDigits(s)): End Function", "[f('d 2024-12-31'), f('none')]", [2024, 1899]),
    ],
)
def test_typed_for_end_and_date_arg_with_possibly_empty_callee(source, call, expected):
    assert _run(source, call) == expected


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (_MAYBE_TRUE + "Function G(n As Long) As Boolean: G = Found(n): End Function", "g"),
        (_MAYBE_TRUE + "Function F(n As Long): F = \"ok: \" & CBool(Found(n)): End Function", "f"),
    ],
)
def test_boolean_possibly_empty_callee_stays_refused(source, target):
    answer = _translate(source)[target]
    assert isinstance(answer, Blocker) and answer.word == "Found, which can end without an answer", answer


def test_long_sum_of_cells_with_leading_number_translates_linearly():
    terms = " + ".join(f"r({i})" for i in range(1, 41))
    answer = _translate(f"Function F(r As Range, base As Double)\nF = base + {terms}\nEnd Function")["f"]
    assert isinstance(answer, TranslatedFunction)


def test_long_sum_of_singles_translates_linearly():
    """Asking twice for the kind of each side would double the work with every term, and 60 terms would never end."""
    assert _run(f"Function F(x As Single)\nF = {' + '.join(['x'] * 60)}\nEnd Function", "f(0.5)") == 30


_IS_BLANK = 'Function IsBlank(v): IsBlank = (v = ""): End Function\n'


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        (_IS_BLANK + 'Function F(x, lim As Single)\nIf IsBlank(x) Then\nF = "blank"\nElseIf x = lim Then\nF = "same"\nElse\nF = "other"\nEnd If\nEnd Function', "[f(None, 0.1), f(0.1, 0.1), f(0.2, 0.1)]", ["blank", "same", "other"]),
        (_IS_BLANK + 'Function F(x, lim As Single)\nIf IsBlank(x) Then\nF = "blank"\nElseIf lim > x Then\nF = "below"\nElse\nF = "not below"\nEnd If\nEnd Function', "[f(0.1, 0.1), f(0, 0.1)]", ["not below", "below"]),
        ('Function F(s As String, lim As Single)\nFor i = 1 To Len(s)\nc = Mid(s, i, 1)\nIf c Like "#" Or c = "." Then t = t & c\nNext\nIf t = lim Then F = "same" Else F = "other"\nEnd Function', "[f('a0.1', 0.1), f('a', 0.1), f('a', 0)]", ["same", "other", "same"]),
        ('Function F(s As String, lim As Single)\nIf s = lim Then F = "same" Else F = "other"\nEnd Function', "[f('0.1', 0.1), f('0.2', 0.1)]", ["same", "other"]),
    ],
)
def test_comparing_unknown_or_text_with_single_rounds_to_single(source, call, expected):
    assert _run(source, call) == expected


def test_a_private_function_is_not_seen_by_other_modules():
    """Round and Trim are VBA's own ones, except in the module with a Private function of that name."""
    one = "Private Function Round(x, n): Round = x * n: End Function\nPrivate Function Trim(x): Trim = 5: End Function\nFunction G(x): G = Round(x, 2) + Trim(x): End Function"
    answers = _translate(one, "Function F(x): F = Round(x): End Function\nFunction H(s): H = Trim(s): End Function")
    f, g, h = answers["f"], answers["g"], answers["h"]
    assert isinstance(f, TranslatedFunction) and "return round(x)" in f.code and f.calls == ()
    assert isinstance(h, TranslatedFunction) and '.strip(" ")' in h.code and h.calls == ()
    assert isinstance(g, TranslatedFunction) and set(g.calls) == {"round", "trim"}


def test_a_private_function_of_another_module_is_an_unknown_name():
    answers = _translate("Private Function Net(x): Net = x * 2: End Function", "Function F(x): F = Net(x): End Function", "Function Net2(x): Net2 = x: End Function")
    assert isinstance(answers["f"], Blocker) and answers["f"].word == "Net"
    # A public one is seen everywhere.
    assert isinstance(_translate("Function Net(x): Net = x * 2: End Function", "Function F(x): F = Net(x): End Function")["f"], TranslatedFunction)


_GOOD = "Function G(x): G = x + 1: End Function\n"


def test_a_long_chain_of_constants_stops_only_the_functions_that_use_it():
    chain = "Const C0 = 1\n" + "".join(f"Const C{i} = C{i - 1} + 1\n" for i in range(1, 200))
    answers = _translate(f"{chain}{_GOOD}Function F(x): F = x + C199: End Function\nFunction H(x): H = F(x): End Function")
    assert isinstance(answers["g"], TranslatedFunction)
    assert answers["f"] == Blocker(202, Reason.NOT_YET, "F")
    assert isinstance(answers["h"], Blocker)


def test_a_long_chain_of_calls_stops_only_the_functions_far_from_its_end():
    """The others still see that the function they call gives a number, also those that were reached before it got too deep."""
    chain = "".join(f"Function F{i}(x): F{i} = F{i + 1}(x) + 1: End Function\n" for i in range(200))
    answers = _translate(f"{_GOOD}{chain}Function F200(x) As Long: F200 = x: End Function")
    assert isinstance(answers["g"], TranslatedFunction) and isinstance(answers["f0"], Blocker)
    translated = {i: answer.code for i in range(200) if isinstance(answer := answers[f"f{i}"], TranslatedFunction)}
    assert 199 in translated
    assert all(f"return f{i + 1}(x) + 1" in code for i, code in translated.items())


@pytest.mark.parametrize("operator", ["&", "+"])
def test_a_very_long_expression_stops_only_its_function(operator):
    answers = _translate(f"{_GOOD}Function F(x)\nF = {f' {operator} '.join(['x'] * 1000)}\nEnd Function\nFunction H(x): H = F(x): End Function")
    assert isinstance(answers["g"], TranslatedFunction)
    assert isinstance(answers["f"], Blocker) and isinstance(answers["h"], Blocker)


def test_a_long_enum():
    members = "\n".join(f"M{i}" for i in range(1200))
    assert _run(f"Enum E\n{members}\nEnd Enum\n{_GOOD}Function F(x): F = x + M1199: End Function", "[f(1), g(1)]") == [1200, 2]


def test_the_members_of_an_enum_are_plain_numbers():
    source = "Private Const Start = 5\nEnum Step\nNone_\nFirst\nSecond\nTenth = 10\nEleventh\nFrom_ = Start\nNext_\nEnd Enum\nFunction F(x): F = x + Second + Eleventh + Next_: End Function"
    answer = _translate(source)["f"]
    assert isinstance(answer, TranslatedFunction)
    assert "SECOND = 2" in answer.constants and "ELEVENTH = 11" in answer.constants
    assert _run(source, "f(1)") == 20


def test_exit_do_beside_a_while_loop():
    source = "Function F(n As Long)\nDo\nWhile n < 5\nn = n + 1\nWend\nIf n > 4 Then Exit Do\nLoop\nF = n\nEnd Function"
    assert _run(source, "[f(1), f(7)]") == [5, 7]


# Functions with the names of VBA's own ones, which only their own module sees.
_PRIVATE = """Private Function Trim(x): Trim = 5: End Function
Private Function Round(x, n): Round = x * n: End Function
Private Function Len(r): Len = r(1) + r.Rows.Count: End Function
Private Function Val(s): Val = s: End Function
Private Function Fix(x)
Dim v
If x > 0 Then v = x
Fix = v
End Function
"""


@pytest.mark.parametrize(
    ("source", "call", "expected"),
    [
        ('Function F(s)\nv = Trim(s)\nF = v & "x"\nEnd Function', "f(' a ')", "ax"),
        ("Function F(s): F = Trim(s): End Function", "f(5)", "5"),
        ("Function F(s)\nv = Trim(s)\nF = v + 1\nEnd Function", "f(' 2 ')", 3),
        ('Function F(s): F = Trim(s) & "x": End Function', "f(' a ')", "ax"),
        ("Function F(x): F = Round(x) + 1: End Function", "f(2.5)", 3),
        ('Function F(x): F = Fix(x) & "": End Function', "f(-2.5)", "-2"),
        ("Function F(s As String, t)\nIf Val(s) = t Then F = 1 Else F = 2\nEnd Function", "[f('5', '5'), f('5', 6)]", [1, 2]),
        ("Function F(s): F = VBA.Trim(s): End Function", "f(' a ')", "a"),
        ("Function F(v): F = Len(v): End Function", "f('abc')", 3),
    ],
)
def test_a_private_function_does_not_change_vbas_own_one_for_other_modules(source, call, expected):
    assert _run(source, call, _PRIVATE) == expected


@pytest.mark.parametrize(
    "modules",
    [
        # VBA calls the Public one of the second module, which is refused because Python has one name for both.
        ("Private Function Trim(x): Trim = 5: End Function", "Function Trim(x): Trim = 6: End Function", "Function F(s): F = Trim(s): End Function"),
        # VBA calls the one of its own module.
        ("Private Function Trim(x): Trim = 5: End Function", "Private Function Trim(x): Trim = 6: End Function\nFunction F(s): F = Trim(s): End Function"),
    ],
)
def test_a_name_that_two_functions_have_is_refused_for_every_caller(modules):
    answers = _translate(*modules)
    assert isinstance(answers["trim"], Blocker) and answers["trim"].reason is Reason.TWICE
    assert isinstance(answers["f"], Blocker) and answers["f"].reason is Reason.CALLS


def test_a_caller_of_vbas_own_function_takes_what_that_one_takes():
    """The cells that call F are checked for what Trim does with text, and not for what the Private one does."""
    answer = _translate(_PRIVATE, "Function F(s): F = Trim(s): End Function")["f"]
    assert isinstance(answer, TranslatedFunction) and answer.arguments == (Kind.TEXT,)


_LONG = " + ".join(["1"] * 1000)


@pytest.mark.parametrize(
    "source",
    [
        f"Const C = {_LONG}\nFunction F(x): F = x + C: End Function",
        f"Enum E\nA = {_LONG}\nB\nEnd Enum\nFunction F(x): F = x + B: End Function",
        f"Function F(x, Optional y = {_LONG}): F = x + y: End Function",
    ],
    ids=["constant", "enum member", "default"],
)
def test_a_very_long_expression_outside_the_statements_stops_only_what_uses_it(source):
    answers = _translate(_GOOD + source)
    assert isinstance(answers["g"], TranslatedFunction) and isinstance(answers["f"], Blocker)


def test_an_expression_with_a_hundred_operators_is_still_translated():
    assert _run(f"Function F(s As String)\nF = {' & '.join(['s'] * 101)}\nEnd Function", "len(f('ab'))") == 202


@pytest.mark.parametrize(
    "declaration",
    [
        f"Private Const C = {_LONG}",
        f"Private Enum E\nB = {_LONG}\nC\nEnd Enum",
        "#If Win64 Then\nPrivate Const C = 1\n#Else\nPrivate Const C = 2\n#End If",
        "#If Win64 Then\nPrivate Enum E\nB\nC\nEnd Enum\n#End If",
        "Private Enum E\n#If Win64 Then\nB\n#End If\nC\nEnd Enum",
    ],
    ids=["deep constant", "deep enum", "conditional constant", "conditional enum", "enum with directive"],
)
def test_a_refused_constant_still_hides_another_modules_constant(declaration):
    first = f"{declaration}\n{_GOOD}Function F(x): F = x + C: End Function\nFunction H(x): H = F(x): End Function\n"
    answers = _translate(first, "Public Const C = 9\n")
    assert isinstance(answers["g"], TranslatedFunction)
    assert isinstance(answers["f"], Blocker) and isinstance(answers["h"], Blocker)
