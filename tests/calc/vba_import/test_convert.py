# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for replacing calls in formulas, for Excel's saved answers and for the report."""

from __future__ import annotations

import ast
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
import zipfile

import pytest

from plugin.calc.vba_import import dialog
from plugin.calc.vba_import.convert import NotConverted, Outcome, Plan, _defined_names, _new_script, _with_callers, _without_block, _Workbook
from plugin.calc.vba_import.dialog import report
from plugin.calc.vba_import.kinds import Kind
from plugin.calc.vba_import.parser import parse_module
from plugin.calc.vba_import.saved_answers import ERROR, excel_answers
from plugin.calc.vba_import.scope import Blocker, Project, Reason
from plugin.calc.vba_import.survey import CallingCell, SurveyedFunction, called_names, replace_calls
from plugin.calc.vba_import.translate import TranslatedFunction, translate
from plugin.doc.compound_undo import undo_unavailable_error, undo_unavailable_user_message

_SOURCE = """
Function Fee(x): Fee = x * 2: End Function
Function Note(s As String, Optional n As Long = 1) As String: Note = s & n: End Function
Function Late(b As Boolean): Late = b: End Function
Function Total(x): Total = Fee(x) + 1: End Function
Function Today2(): Today2 = Now: End Function
Function Over(r As Range, limit): For Each c In r: If c > limit Then Over = Over + 1
Next: End Function
"""


def _surveyed(cells: dict[str, list[CallingCell]] | None = None) -> dict[str, SurveyedFunction]:
    module = parse_module("M", _SOURCE)
    answers = translate(Project([module]))
    return {name: SurveyedFunction(next(p for p in module.procedures if p.name.lower() == name), module, answer, (cells or {}).get(name, [])) for name, answer in answers.items()}


def _translated() -> dict[str, TranslatedFunction]:
    return {name: f.python for name, f in _surveyed().items() if isinstance(f.python, TranslatedFunction)}


def test_replace_calls_keeps_everything_else():
    formula = """=IF(C2>0;ROUND(FEE(B2*12;"x;)(");2);0)+SUM({1;2|"}"})+'a(b'.A1+(1+NOW())+FEE(FEE(A1);;2)+STDEV.S(A1)"""
    seen = []
    assert replace_calls(formula, lambda name, arguments: seen.append((name, arguments))) == formula
    assert seen == [
        ("FEE", ["B2*12", '"x;)("']),
        ("ROUND", ['FEE(B2*12;"x;)(")', "2"]),
        ("IF", ["C2>0", 'ROUND(FEE(B2*12;"x;)(");2)', "0"]),
        ("SUM", ['{1;2|"}"}']),
        ("NOW", []),
        ("FEE", ["A1"]),
        ("FEE", ["FEE(A1)", "", "2"]),
        ("STDEV.S", ["A1"]),
    ]


class _NoFormats(_Workbook):
    """Cells without a document: none of them has a date or logical format."""

    def __init__(self, formula: str) -> None:
        self.cells = {("S", "A1"): CallingCell("S", 0, 0, formula)}
        self.called = {name: function for name, function in _surveyed().items() if name != "late"}
        self.excel = self.before = {}
        self.doc = type("Doc", (), {"Sheets": type("Sheets", (), {"getByName": lambda self, name: type("Sheet", (), {"isProtected": lambda self: False})()})()})()

    def has_format(self, sheet: str, argument: str, format_type: int) -> bool:
        assert argument != "A:A"  # looking at every cell of what is too large takes long
        return False

    def range_name(self, sheet: str, argument: str) -> Any:
        return SimpleNamespace(getReferredCells=lambda: object()) if argument.strip() in {"RATE", "PRICES", "MOVING"} else None

    def cells_of(self, sheet: str, argument: str) -> Any:
        size = {"A1": 0, "$S.A$1": 0, "RATE": 0, "A1:A9": 8, "PRICES": 5, "A:A": 1048575, "A1:A249999": 249998, "A1:A250000": 249999}.get(argument)
        address = SimpleNamespace(StartRow=0, EndRow=size, StartColumn=0, EndColumn=0)
        return None if size is None else SimpleNamespace(getRangeAddress=lambda: address)


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=FEE(B2)", '=PY("fee(data)"; B2)'),
        ("=IF(C2>0;ROUND(fee(B2*12);2);0)", '=IF(C2>0;ROUND(PY("fee(data)"; B2*12);2);0)'),
        ('=NOTE("a;b"; 2)&NOTE(FEE(A1))', '=PY("note_(data[0], data[1])"; "a;b"; 2)&PY("note_(data)"; PY("fee(data)"; A1))'),
        ("=FEE(IF(A1>2;3;4))", '=PY("fee(data)"; IF(A1>2;3;4))'),
        ("=FEE(ISOWEEKNUM(A1))", '=PY("fee(data)"; ISOWEEKNUM(A1))'),
        # A blank cell is 0 in =PY(), and nothing in a range.
        ("=NOTE($S.A$1;B2)", '=PY("note_(data[0], data[1])"; $S.A$1:A$1; B2)'),
        ("=LATE(A1>2)", '=PY("late(data)"; A1>2)'),
        # A logical value counts as -1 in VBA and arrives as 1 here.
        ("=FEE(A1>2)", None),
        ("=FEE(NOT(A1))", None),
        ("=FEE(TRUE())", None),
        ("=NOTE(A1;)", None),
        ("=FEE()", None),
        ("=FEE(1;2)", None),
        ("{=FEE(B2)}", None),
        ("=OVER(A1:A9;3)", '=PY("over(data[0], data[1])"; A1:A9; 3)'),
        ("=OVER(PRICES;3)", '=PY("over(data[0], data[1])"; PRICES; 3)'),
        ("=OVER(RATE;3)", '=PY("over(data[0], data[1])"; RATE:RATE; 3)'),
        ("=NOTE(RATE)", '=PY("note_(data)"; RATE:RATE)'),
        ("=OVER(A1;3)", '=PY("over(data[0], data[1])"; A1:A1; 3)'),
        ("=OVER(OFFSET(A1;1;0;5);3)", '=PY("over(data[0], data[1])"; OFFSET(A1;1;0;5); 3)'),
        # A value is an error where VBA wants a range, and =PY() does not take a whole column.
        ("=OVER(A1+1;3)", None),
        ("=OVER(OFFSET(A1;1;0)*(1+2);3)", None),
        ("=OVER({1;2};3)", None),
        ("=OVER(A:A;3)", None),
        ("=OVER(A1:A249999;3)", '=PY("over(data[0], data[1])"; A1:A249999; 3)'),
        ("=OVER(A1:A250000;3)", None),  # one cell too many with the 3
        ("=FEE(A1:A9)", None),
        ("=FEE(PRICES)", None),
        ("=FEE(MOVING)", None),
        ("=NOTE(MOVING)", None),
        ("=FEE($S.B:B)", None),
        ("=TODAY2()", None),
        ("=FEE(B2)+TODAY2()", None),
    ],
)
def test_new_formula(formula, expected):
    functions = {name: function if name != "note" else TranslatedFunction(**{**vars(function), "name": "note_"}) for name, function in _translated().items()}
    assert _NoFormats(formula).new_formula(("S", "A1"), functions) == expected


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("Function F(d): F = d + 30: End Function", Kind.NUMBER),
        ("Function F(d As Double): F = \"Due \" & (d + 30): End Function", Kind.NUMBER),
        ("Function F(d): F = \"Due \" & (d + 30): End Function", Kind.ANY),
        ("Function F(d): F = G(d + 30): End Function\nFunction G(s As String): G = s: End Function", Kind.ANY),
    ],
)
def test_a_number_that_ends_as_text_must_not_be_a_date(source, kind):
    answer = translate(Project([parse_module("M", source)]))["f"]
    assert isinstance(answer, TranslatedFunction) and answer.arguments == (kind,)


@pytest.mark.parametrize("formula", ["=FEE(A1))", "=FEE(A1", "=)"])
def test_a_formula_with_a_missing_bracket_stays(formula):
    assert replace_calls(formula, lambda _name, _arguments: "x") == formula
    assert _NoFormats(formula).new_formula(("S", "A1"), _translated()) is None


def test_calls_in_an_array_formula_are_found():
    assert called_names("{=FEE({1;2})+note(A1)}") == {"fee", "note"}


def test_functions_that_call_a_wrong_one_are_wrong_too():
    assert _with_callers({"fee"}, _translated()) == {"fee", "total"}


def test_the_block_in_the_initialization_script_is_replaced():
    functions = _translated()
    script = _new_script("import math\nx = 5", functions)
    assert script.startswith("import math\nx = 5\n\n\n# --- VBA functions") and "def total(x):" in script
    assert _without_block(script) == "import math\nx = 5"
    assert _without_block(script + "y = 6\n") == "import math\nx = 5\ny = 6"
    assert _new_script(script, functions) == script
    used = script + "\n\ncached = fee(1)\n"
    assert _new_script(used, functions) == used


def test_an_earlier_conversion_is_kept():
    """Cells may call it, and the VBA of the function may be gone or changed to something that stays VBA."""
    functions = _translated()
    old = _new_script("x = 5", {name: function for name, function in functions.items() if name in ("fee", "note")})
    assert "import writeragent.scripting.vba as vba\n" in old
    new = _new_script(old, {"fee": TranslatedFunction(**{**vars(functions["fee"]), "code": "def fee(x):\n    return 1\n"})})
    assert _defined_names(ast.parse(new)) == {"x", "fee", "note"} and new.count("def fee(") == 1 and "return 1" in new
    assert "import writeragent.scripting.vba as vba\n" in new


def test_a_kept_function_does_not_get_another_constant():
    """Its cells are not compared again."""
    fee, note = (_translated()[name] for name in ("fee", "note"))
    old = _new_script("", {"fee": TranslatedFunction(**{**vars(fee), "constants": ("RATE = 0.2",), "code": "def fee(x):\n    return x * RATE\n"})})
    assert _new_script(old, {"note": TranslatedFunction(**{**vars(note), "constants": ("RATE = 0.2",)})}).count("RATE = ") == 1
    with pytest.raises(NotConverted, match="fee from an earlier conversion needs another value of RATE"):
        _new_script(old, {"note": TranslatedFunction(**{**vars(note), "constants": ("RATE = 0.5",)})})


def test_names_that_a_script_defines():
    """A name inside one of its functions is no clash, and neither is an import that both have."""
    code = "import math\nimport statistics\nimport re as r\nRATE = 5\nfor i in range(3):\n    a, b = i, i\ndef f(x):\n    fee = x\nclass C:\n    late = 1\nimport vba\nfrom cmath import phase as math\nd = [fee * 2 for fee in (1, 2) if (last := fee)]"
    assert _defined_names(ast.parse(code)) == {"r", "RATE", "i", "a", "b", "f", "C", "vba", "math", "d", "last"}


def _workbook(path, application="Microsoft Excel"):
    relations = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    with zipfile.ZipFile(path, "w") as file:
        file.writestr("docProps/app.xml", f"<Properties><Application>{application}</Application></Properties>")
        file.writestr("xl/workbook.xml", f'<workbook {main}><sheets><sheet name="My sheet" sheetId="1" r:id="rId1"/></sheets></workbook>')
        file.writestr("xl/_rels/workbook.xml.rels", f'<Relationships {relations}><Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        cells = """<c r="A1"><f t="shared" ref="A1:A2" si="0">Fee(B1)</f><v>715.52001953125</v></c><c r="A2"><f t="shared" si="0"/><v>3</v></c>
            <c r="A3" t="str"><f>Note(B1)</f><v>a1</v></c><c r="A4" t="b"><f>Late(B1)</f><v>1</v></c><c r="A5" t="e"><f>Fee(B9)</f><v>#VALUE!</v></c>
            <c r="A6"><f>Fee(B2)</f></c><c r="A7"><v>9</v></c><c r="A8"><f>Fee(B3)</f><v/></c><c r="A9" t="e"><f>Fee(B4)</f><v>#NAME?</v></c>"""
        file.writestr("xl/worksheets/sheet1.xml", f"<worksheet {main}><sheetData><row>{cells}</row></sheetData></worksheet>")
    return str(path)


def test_excels_saved_answers(tmp_path):
    wanted = {("My sheet", f"A{row}") for row in (*range(1, 7), 8, 9)} | {("Gone", "A1")}
    answers = excel_answers(_workbook(tmp_path / "a.xlsm"), wanted)
    # A2 is a filled-down formula: the file has its text only in A1.
    assert answers == {("My sheet", "A1"): 715.52001953125, ("My sheet", "A2"): 3.0, ("My sheet", "A3"): "a1", ("My sheet", "A4"): 1.0, ("My sheet", "A5"): ERROR}
    assert excel_answers(_workbook(tmp_path / "b.xlsm", application="LibreOffice"), wanted) == {}


def test_answers_are_compared_with_excels_first():
    workbook = _NoFormats("=FEE(B2)")
    workbook.excel = {("S", "A1"): 3.0, ("S", "A2"): ERROR}
    workbook.before = {("S", "A1"): 99.0, ("S", "A3"): "3"}
    outcome = Outcome(_surveyed()["fee"])
    workbook.compare(("S", "A1"), 3.0000000001, outcome)
    workbook.compare(("S", "A2"), ERROR, outcome)
    workbook.compare(("S", "A3"), "3", outcome)
    workbook.compare(("S", "A4"), 5.0, outcome)
    workbook.compare(("S", "A5"), ERROR, outcome)
    assert (outcome.from_excel, outcome.as_before, outcome.unchecked, outcome.errors, outcome.why_not) == (1, 1, 1, 2, "")
    workbook.compare(("S", "A3"), 3.0, outcome)  # a number is not the same as its text
    assert outcome.why_not == "S.A3 gave 3.0 instead of '3'."


def test_the_report_names_what_stays_and_why():
    cell = CallingCell("S", 0, 0, "")
    functions = _surveyed({"fee": [cell, cell, cell], "today2": [cell]})
    outcomes = [Outcome(functions["late"]), Outcome(functions["today2"], why_not=Blocker(6, Reason.CHANGES, "Now").message()), Outcome(functions["fee"], from_excel=1, as_before=1, errors=2, left=["S.A3"])]
    summary, lines = report(Plan(outcomes, {("S", "A1"): ""}, "", {}), macros_on=False)
    assert summary.startswith("VBA functions that can be converted: 2 of 3. Cells that would change: 1. Macros are off")
    assert lines.split("\n\n")[:-1] == [
        "Fee can be converted. Cells that give the answer Excel saved: 1. Cells that give the answer they show now: 1. Cells that give an error, and gave one before or had no answer: 2. Cells that keep calling the VBA function: S.A3.",
        "Late can be converted. No cell calls it.",
        "Today2 stays VBA. Line 6 gives another answer on each run (Now). Cells that call it: 1.",
    ]
    assert lines.split("\n\n")[-1].startswith("A cell keeps calling a function that can be converted when")
    assert "Macros" not in report(Plan(outcomes, {}, "", {}), macros_on=True)[0]
    summary, lines = report(Plan(outcomes, {}, "", {}, ["S.A3", "S.A4"]), macros_on=False)
    assert "Converting makes 2 of them do that now" in summary and "after converting: S.A3, S.A4." in lines


def test_the_dialog_is_for_the_window_whose_menu_was_used():
    ctx, frame = MagicMock(), MagicMock()
    with patch.object(dialog, "msgbox") as msgbox, patch.object(dialog, "get_document_from_frame", return_value=None) as found, patch.object(dialog, "get_desktop") as desktop:
        dialog.show_vba_dialog(ctx, frame)
    found.assert_called_once_with(frame)
    desktop.assert_not_called()
    msgbox.assert_called_once_with(ctx, "Convert VBA Functions to Python", "Active document is not a spreadsheet.")


def test_the_dialog_says_when_nothing_was_changed_because_undo_is_off():
    ctx, frame = MagicMock(), MagicMock()
    plan = Plan([Outcome(_surveyed()["fee"])], {}, "", {})
    with (
        patch.object(dialog, "msgbox") as msgbox,
        patch.object(dialog, "get_document_from_frame"),
        patch.object(dialog, "is_calc", return_value=True),
        patch.object(dialog, "plan_conversion", return_value=plan),
        patch.object(dialog, "load_writeragent_dialog_detail", return_value=(MagicMock(), None)),
        patch.object(dialog, "run_dialog_with_listeners", side_effect=lambda _dialog, ok, _cancel: ok.on_action_performed(None)),
        patch.object(dialog, "apply", side_effect=undo_unavailable_error("this conversion")),
    ):
        dialog.show_vba_dialog(ctx, frame)
    msgbox.assert_called_once_with(ctx, "Convert VBA Functions to Python", undo_unavailable_user_message())


def test_a_report_dialog_that_does_not_load_shows_why():
    plan = Plan([Outcome(_surveyed()["fee"])], {}, "", {})
    with (
        patch.object(dialog, "msgbox") as msgbox,
        patch.object(dialog, "get_document_from_frame"),
        patch.object(dialog, "is_calc", return_value=True),
        patch.object(dialog, "plan_conversion", return_value=plan),
        # The loader itself runs; only the UNO call that creates the dialog fails.
        patch("plugin.chatbot.dialogs._create_xdl_dialog", return_value=(None, "XDL-FAILURE-7")),
    ):
        dialog.show_vba_dialog(MagicMock(), MagicMock())
    msgbox.assert_called_once()
    assert "XDL-FAILURE-7" in msgbox.call_args.args[2]


@pytest.mark.parametrize(
    ("content", "is_fixed"),
    [
        ("$Sheet1.$A$1", True),
        ("$'My rates'.$A$1:$B$9", True),
        ("Sheet1.$A$1", False),  # without $ the sheet is relative: used on Sheet2, this name is Sheet2.A1
        ("'My rates'.$A$1:$B$9", False),
        ("$Sheet1.$A1", False),
    ],
)
def test_a_name_with_a_relative_sheet_stands_for_other_cells(content, is_fixed):
    name = MagicMock(**{"getContent.return_value": content})
    names = MagicMock(**{"hasByName.return_value": True, "getByName.return_value": name})
    workbook = _Workbook.__new__(_Workbook)
    workbook.doc = SimpleNamespace(Sheets=MagicMock(**{"getByName.return_value": SimpleNamespace(NamedRanges=names)}), NamedRanges=names)
    assert (workbook.cells_of("Sheet2", "Rates") is not None) is is_fixed
