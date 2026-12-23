# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the VBA parser."""

from __future__ import annotations

import pytest

from plugin.calc.vba_import.nodes import (
    Assign,
    Binary,
    Branch,
    Call,
    CallStmt,
    Case,
    CaseIs,
    Comment,
    Declare,
    Do,
    Exit,
    Expr,
    For,
    ForEach,
    GoTo,
    If,
    Label,
    LoopTest,
    Member,
    Module,
    Name,
    NamedArg,
    Number,
    ObjectExpr,
    Omitted,
    OnError,
    OtherStmt,
    Parameter,
    Procedure,
    Select,
    Span,
    Stmt,
    Text,
    Unary,
    Variable,
    With,
    walk,
)
from plugin.calc.vba_import.parser import parse_module


def _function(body: str, header: str = "Function F(a, b)") -> Procedure:
    procedure = parse_module("Module1", f"{header}\n{body}\nEnd Function\n").procedures[0]
    assert procedure.problem is None, procedure.problem
    return procedure


def _statement(source: str) -> Stmt:
    (statement,) = _function(source).body
    return statement


def _value(source: str) -> Expr:
    statement = _statement(f"x = {source}")
    assert isinstance(statement, Assign)
    return statement.value


A, B, C, X = Name("a"), Name("b"), Name("c"), Name("x")
ONE, TWO, THREE = Number("1"), Number("2"), Number("3")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Order of operators, [MS-VBAL] 5.6.9: the minus sign stands between ^ and *.
        ("-2 ^ 3", Unary("-", Binary("^", TWO, THREE))),
        ("2 ^ -1", Binary("^", TWO, Unary("-", ONE))),
        ("1 ^ 2 ^ 3", Binary("^", Binary("^", ONE, TWO), THREE)),
        ("1 + 2 Mod 3", Binary("+", ONE, Binary("mod", TWO, THREE))),
        ("1 \\ 2 * 3", Binary("\\", ONE, Binary("*", TWO, THREE))),
        ("1 & 2 + 3", Binary("&", ONE, Binary("+", TWO, THREE))),
        ("1 - 2 - 3", Binary("-", Binary("-", ONE, TWO), THREE)),
        ("Not a = b And c", Binary("and", Unary("not", Binary("=", A, B)), C)),
        ("a Or b And c", Binary("or", A, Binary("and", B, C))),
        ("a >= b", Binary(">=", A, B)),
        ("a => b", Binary(">=", A, B)),
        # The sign & is an operator before a name and a type mark after one.
        ("a&b", Binary("&", A, B)),
        ("a& + b", Binary("+", Name("a&"), B)),
        ("&HFF& + 1", Binary("+", Number("&HFF&"), ONE)),
        ('"say ""hi"""', Text('say "hi"')),
        ("f(1, , c)", Call(Name("f"), (ONE, Omitted(), C))),
        ("f(b:=1)", Call(Name("f"), (NamedArg("b", ONE),))),
        ("a.b(1).c", Member(Call(Member(A, "b"), (ONE,)), "c")),
        ("New Collection", ObjectExpr("New Collection", Omitted())),
        ("TypeOf a Is Range", ObjectExpr("TypeOf … Is Range", A)),
    ],
)
def test_expression(source, expected):
    assert _value(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("If a Then x = 1 Else x = 2", If(2, (Branch(2, A, (Assign(2, X, ONE),)),), (Assign(2, X, TWO),))),
        ("If a Then: x = 1: x = 2", If(2, (Branch(2, A, (Assign(2, X, ONE), Assign(2, X, TWO))),), None)),
        ("If a Then\nx = 1\nElseIf b Then\nx = 2\nElse: x = 3\nEnd If", If(2, (Branch(2, A, (Assign(3, X, ONE),)), Branch(4, B, (Assign(5, X, TWO),))), (Assign(6, X, THREE),))),
        (
            "Select Case a\nCase 1, 2: x = 1\nCase 1 To 3, Is > 2\nCase Else\nx = 2\nEnd Select",
            Select(2, A, (Case(3, (ONE, TWO), (Assign(3, X, ONE),)), Case(4, (Span(ONE, THREE), CaseIs(">", TWO)), ()), Case(5, None, (Assign(6, X, TWO),)))),
        ),
        ("For x = 1 To 2 Step 3\nExit For\nNext x", For(2, X, ONE, TWO, THREE, (Exit(3, "for"),))),
        ("For x = 1 To 2: For c = 1 To 3: Next c, x", For(2, X, ONE, TWO, None, (For(2, C, ONE, THREE, None, ()),))),
        ("For Each x In a\nNext", ForEach(2, X, A, ())),
        ("Do While a\nLoop", Do(2, LoopTest("while", A), None, ())),
        ("Do\nLoop Until a", Do(2, None, LoopTest("until", A), ())),
        ("While a\nWend", Do(2, LoopTest("while", A), None, (), is_while=True)),
        ("With a\n.Value = 1\nEnd With", With(2, A, (Assign(3, Member(None, "Value"), ONE),))),
        ("Dim x As Long, c$, a(1 To 3)", Declare(2, "dim", (Variable("x", "long"), Variable("c", "string"), Variable("a", None, (Span(ONE, THREE),))))),
        ("Const x = 1", Declare(2, "const", (Variable("x", None, value=ONE),))),
        ("ReDim Preserve a(3)", Declare(2, "redim preserve", (Variable("a", None, (THREE,)),))),
        ("On Error Resume Next", OnError(2, "next")),
        ("On Error GoTo 0", OnError(2, "0")),
        ("Set x = a", Assign(2, X, A, is_set=True)),
        ("Width = 3", Assign(2, Name("Width"), THREE)),
        ("Foo (a), b", CallStmt(2, Name("Foo"), (A, B))),
        ("Call Foo(a)", CallStmt(2, Call(Name("Foo"), (A,)), ())),
        ("Open a For Input As #1", OtherStmt(2, "Open")),
    ],
)
def test_statement(source, expected):
    assert _statement(source) == expected


def test_labels_and_jumps():
    body = _function("Again: x = 1\nIf a Then 20\nGoTo Again\n20 x = 2").body
    assert body == (Label(2, "Again"), Assign(2, X, ONE), If(3, (Branch(3, A, (GoTo(3, "20"),)),), None), GoTo(4, "Again"), Label(5, "20"), Assign(5, X, TWO))


def test_comments_stay_at_their_place():
    body = _function("' first\nIf a Then ' why\nx = 1 ' one\nEnd If\nRem last").body
    assert body == (Comment(2, "first"), If(3, (Branch(3, A, (Comment(3, "why", is_trailing=True), Assign(4, X, ONE), Comment(4, "one", is_trailing=True))),), None), Comment(6, "last"))


def test_joined_lines_keep_the_line_number_of_the_first():
    body = _function("x = 1 + _\n  2\nx = 3").body
    assert body == (Assign(2, X, Binary("+", ONE, TWO)), Assign(4, X, THREE))


def test_signature():
    f = _function("", "Private Static Function Rate%(ByVal a As Double, b() As String, Optional c = 1, Optional d$)")
    assert (f.name, f.type, f.is_static, f.returns_array) == ("Rate", "integer", True, False)
    assert f.params == (Parameter("a", "double", by_value=True), Parameter("b", "string", is_array=True), Parameter("c", None, optional=True, default=ONE), Parameter("d", "string", optional=True))
    f = _function("", "Function Split2(ParamArray a()) As String()")
    assert (f.type, f.returns_array, f.params) == ("string", True, (Parameter("a", None, is_array=True, is_rest=True),))


def test_a_line_that_is_not_understood_refuses_only_its_function():
    module = parse_module("Module1", "Function Bad()\nx = 1\nx = 1 +* 2\nEnd Function\nFunction Good(): Good = 1: End Function\nFunction Mac()\n#If Mac Then\n#End If\nEnd Function\n")
    bad, good, mac = module.procedures
    assert bad.problem is not None and (bad.problem.line, bad.problem.word) == (3, "*")
    assert bad.body == ()
    assert good.problem is None and good.body == (Assign(5, Name("Good"), ONE),)
    assert mac.problem is not None and (mac.problem.line, mac.problem.word) == (7, "#If Mac Then")


def test_a_very_long_expression_reports_its_own_line():
    module = parse_module("Module1", "Function F(x)\nDim i\nFor i = 1 To 3\nx = x + 1\nx = " + " + ".join(["1"] * 400) + "\nNext\nF = x\nEnd Function\n")
    (f,) = module.procedures
    assert f.problem is not None and (f.problem.line, f.problem.word) == (5, "a very long expression")


@pytest.mark.parametrize("line", ["' note: End Function", "Rem note: End Function", "x = 1: Rem note: End Function", 'x = ": End Function"'])
def test_the_end_is_not_in_a_comment_or_a_text(line):
    module = parse_module("Module1", f"Function F()\n{line}\nF = 1: End Function ' done\nFunction G(): End Function\n")
    assert [p.name for p in module.procedures] == ["F", "G"]
    assert module.procedures[0].body[-1] == Assign(3, Name("F"), ONE)


def test_conditional_and_unreadable_module_constants():
    """Constants inside #If keep their names with a refused value; unreadable Enum members and what follows are left out."""
    module = parse_module("Module1", "Enum Size\n  Small\n  Big = 1 +* 2\n  Huge\nEnd Enum\n#If Mac Then\nConst Sep = 1\nDim total\n#Else\n#If Win64 Then\n#End If\nConst Sep = 2\nEnum Fee\n  Low = 1\nEnd Enum\n#End If\nEnum Mode\n#If Mac Then\n  First\n#Else\n  First = 2\n#End If\n  Second\nEnd Enum\n#Const Test = 1\nConst Last = 3\n")
    assert module.constants.keys() == {"small", "last", "sep", "low", "first", "second"} and module.variables == {"total"}
    assert module.constants["small"].value == Number("0") and module.constants["last"].value == THREE
    for name in ("sep", "low", "first", "second"):
        value = module.constants[name].value
        assert value is not None and any(isinstance(node, ObjectExpr) for node in walk(value))


def test_module_level():
    module = parse_module(
        "Module1",
        "Option Compare Text\nOption Base 1\nPublic Const Rate# = 2, Name = \"x\"\nDim total As Double, seen()\n"
        'Private Declare PtrSafe Function Tick Lib "kernel32" () As Long\nType Point\n  x As Long\nEnd Type\nEnum Size\n  Small\n  Big = 3\n  Huge\nEnd Enum\n',
    )
    assert module == Module(
        "Module1",
        compare_text=True,
        lower_bound=1,
        constants={
            "rate": Variable("Rate", "double", value=TWO),
            "name": Variable("Name", None, value=Text("x")),
            "small": Variable("Small", "long", value=Number("0")),
            "big": Variable("Big", "long", value=THREE),
            "huge": Variable("Huge", "long", value=Number("4")),
        },
        variables={"total", "seen"},
        dll_functions={"tick"},
    )
