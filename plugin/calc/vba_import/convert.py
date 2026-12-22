# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Makes cells call the Python of their VBA functions, and keeps only what gives the answers it should.

The functions go into the workbook's initialization script, and ``=COMMISSION(B2)`` becomes
``=PY("commission(data)"; B2)``. When one cell differs from the answer that Excel saved in it, the
function stays VBA, and so do the functions that call it.

That is found out in a hidden copy. With macros off, a cell that calls a VBA function shows the answer
from the file only until something makes it recalculate, and undo does not bring that answer back.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import os
import re
import tempfile
from typing import Any
import uuid

import uno

from plugin.calc.address_utils import format_address
from plugin.calc.calc_utils import FORMULA_RESULT_VALUE
from plugin.calc.vba_import.kinds import Kind
from plugin.calc.vba_import.nodes import key
from plugin.calc.vba_import.saved_answers import ERROR, excel_answers
from plugin.calc.vba_import.scope import Blocker
from plugin.calc.vba_import.survey import CallingCell, SurveyedFunction, called_names, replace_calls, survey
from plugin.calc.vba_import.translate import TranslatedFunction, script
from plugin.doc.text_helpers import get_document_path
from plugin.framework.errors import best_effort
from plugin.framework.i18n import _
from plugin.framework.scratch_writer import load_scratch_document
from plugin.framework.uno_context import get_desktop
from plugin.scripting.document_scripts import get_calc_init_script, set_calc_init_script
from plugin.scripting.named_scripts import script_body_hash
from plugin.scripting.venv_worker import run_code_in_user_venv

Cells = dict[tuple[str, str], CallingCell]  # by sheet name and address
Formulas = dict[tuple[str, str], str]

_START = "# --- VBA functions, converted by WriterAgent ---"
_END = "# --- end of the VBA functions ---"
_BLOCK_RE = re.compile(rf"\n*{_START}\n.*?{_END}\n?", re.DOTALL)
_CELL_RE = re.compile(r"\s*(?:\$?(?:'(?P<quoted>(?:[^']|'')+)'|(?P<sheet>[^.'!;()\s]+))\.)?(?P<cell>\$?[A-Z]{1,3}\$?[0-9]+)\s*")
# An argument that is a logical value. =PY() gets 1 or 0 for it, and VBA counts True as -1.
_LOGICAL_RE = re.compile(r"\s*(?:TRUE|FALSE|NOT|AND|OR|XOR|EXACT|IS[A-Z]+)\s*|.*[<>=].*", re.DOTALL | re.IGNORECASE)
_DATE_FORMAT, _LOGICAL_FORMAT = 2, 1024  # com.sun.star.util.NumberFormat


class NotConverted(Exception):
    """Nothing was changed; the message says why."""


@dataclass
class Outcome:
    """What became of one function."""

    function: SurveyedFunction
    why_not: str = ""  # empty: converted
    from_excel: int = 0  # cells that give the answer Excel saved
    as_before: int = 0  # cells that show what they showed before
    unchecked: int = 0  # cells with no answer from before
    left: list[str] = field(default_factory=list)  # cells that still call the VBA function


@dataclass(frozen=True)
class Plan:
    outcomes: list[Outcome]
    formulas: Formulas
    script: str  # the whole initialization script
    cells: Cells


def _written(answer: object) -> str:
    return _("an error") if answer is ERROR else repr(answer)


def _shown(cell: Any) -> object:
    if cell.getError():
        return ERROR
    return cell.getValue() if cell.FormulaResultType2 == FORMULA_RESULT_VALUE else cell.getString()


def _uno_cell(doc: Any, cell: CallingCell) -> Any:
    return doc.Sheets.getByName(cell.sheet).getCellByPosition(cell.column, cell.row)


def _same(expected: object, got: object) -> bool:
    if isinstance(expected, float) and isinstance(got, float):
        return abs(expected - got) <= 1e-9 * max(1.0, abs(expected))
    return expected == got


class _Workbook:
    """The cells that call VBA functions, with their answers from before the change."""

    doc: Any
    functions: dict[str, SurveyedFunction]
    cells: Cells
    excel: dict[tuple[str, str], object]  # the answers that Excel saved
    before: dict[tuple[str, str], object]  # what the cells show now

    def __init__(self, doc: Any, functions: dict[str, SurveyedFunction]) -> None:
        self.doc = doc
        self.functions = functions
        self.cells = {(c.sheet, format_address(c.column, c.row)): c for f in functions.values() for c in f.cells}
        path = None if doc.isModified() else get_document_path(doc)
        wanted = self.cells.keys()
        self.excel = best_effort(lambda: excel_answers(path, wanted), "read the answers saved in the workbook", {}) if path and path.lower().endswith(".xlsm") else {}
        # An error here often means only that macros are off, so it says nothing about the function.
        self.before = {place: answer for place, cell in self.cells.items() if (answer := _shown(_uno_cell(doc, cell))) is not ERROR}

    def has_format(self, sheet: str, argument: str, format_type: int) -> bool:
        match = _CELL_RE.fullmatch(argument)
        if match is None:
            return False
        named = match["sheet"] or (match["quoted"] or "").replace("''", "'")
        cell = self.doc.Sheets.getByName(named or sheet).getCellRangeByName(match["cell"])
        return bool(self.doc.getNumberFormats().getByKey(cell.NumberFormat).Type & format_type)

    def is_logical(self, sheet: str, argument: str) -> bool:
        outside = re.sub(r'"[^"]*"', "", argument)
        while (shorter := re.sub(r"\([^()]*\)", "", outside)) != outside:
            outside = shorter
        return _LOGICAL_RE.fullmatch(outside) is not None or self.has_format(sheet, argument, _LOGICAL_FORMAT)

    def new_formula(self, place: tuple[str, str], functions: dict[str, TranslatedFunction]) -> str | None:
        """The formula with ``=PY()`` for the calls of *functions*; None when it has to stay as it is."""
        cell = self.cells[place]
        stays = False

        def replace(name: str, arguments: list[str]) -> str | None:
            nonlocal stays
            function = functions.get(key(name))
            if function is None:
                return None
            for argument, kind in zip(arguments, function.arguments, strict=False):
                stays |= not argument.strip()
                stays |= kind is not Kind.FLAG and self.is_logical(cell.sheet, argument)
                stays |= kind in (Kind.TEXT, Kind.ANY) and self.has_format(cell.sheet, argument, _DATE_FORMAT)
            stays |= not function.required <= len(arguments) <= len(function.arguments)
            values = ["data"] if len(arguments) == 1 else [f"data[{i}]" for i in range(len(arguments))]
            return f'PY("{function.name}({", ".join(values)})"{"".join("; " + argument.strip() for argument in arguments)})'

        formula = replace_calls(cell.formula, replace)
        is_locked = cell.formula.startswith("{") or self.doc.Sheets.getByName(cell.sheet).isProtected()  # {=F()} is an array formula
        return None if stays or is_locked or formula == cell.formula else formula

    def try_out(self, own_script: str, functions: dict[str, TranslatedFunction]) -> tuple[Formulas, dict[str, Outcome]]:
        """The new formulas, and how their answers in a copy of the workbook compare."""
        formulas = {place: formula for place in self.cells if (formula := self.new_formula(place, functions)) is not None}
        outcomes = {name: Outcome(self.functions[name]) for name in functions}
        with tempfile.TemporaryDirectory() as folder:
            url = uno.systemPathToFileUrl(os.path.join(folder, "copy.ods"))
            self.doc.storeToURL(url, ())
            copy = load_scratch_document(get_desktop(), url, normal_view=True)
            try:
                _store_script(copy, _init_script(own_script, functions))
                for place, cell in self.cells.items():
                    if place in formulas:
                        _uno_cell(copy, cell).setFormula(formulas[place])
                    elif place in self.before and not cell.formula.startswith("{"):  # macros are off in the copy
                        _uno_cell(copy, cell).setDataArray(((self.before[place],),))
                copy.calculate()
                for place, cell in self.cells.items():
                    for name in called_names(cell.formula) & functions.keys():
                        if place in formulas:
                            self.compare(place, _shown(_uno_cell(copy, cell)), outcomes[name])
                        else:
                            outcomes[name].left.append(".".join(place))
            finally:
                copy.close(True)
        return formulas, outcomes

    def compare(self, place: tuple[str, str], got: object, outcome: Outcome) -> None:
        expected = self.excel.get(place, self.before.get(place))
        if expected is None:
            outcome.unchecked += 1
        elif not _same(expected, got):
            outcome.why_not = outcome.why_not or _("{0} gave {1} instead of {2}.").format(".".join(place), _written(got), _written(expected))
        elif place in self.excel:
            outcome.from_excel += 1
        else:
            outcome.as_before += 1


def _defined_names(code: str) -> set[str]:
    """The names that a script defines at any level."""
    names = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
    return names


def _with_callers(names: set[str], functions: dict[str, TranslatedFunction]) -> set[str]:
    """*names* and every function that calls one of them, through any number of calls."""
    while more := {name for name, function in functions.items() if name not in names and names & set(function.calls)}:
        names = names | more
    return names


def _without_block(code: str) -> str:
    return _BLOCK_RE.sub("\n", code).strip("\n")


def _init_script(own: str, functions: dict[str, TranslatedFunction]) -> str:
    """The workbook's *own* initialization script with the block of converted functions."""
    if not functions:
        return own
    return f"{own}\n\n\n{_START}\n{script([*functions.values()])}{_END}\n".lstrip()


def _check_script(code: str) -> None:
    """Run the script in a session of its own: a broken one would break every =PY() cell in the workbook."""
    answer = run_code_in_user_venv("0", init_script=code, init_session_id=f"vba-check-{uuid.uuid4()}", init_script_hash=script_body_hash(code), python_tool_domain="")
    if answer.get("status") != "ok":
        raise NotConverted(_("Python could not run the converted functions: {0}").format(answer.get("message") or answer.get("error")))


def _store_script(doc: Any, code: str) -> None:
    error = set_calc_init_script(doc, code)
    if error is not None:
        raise NotConverted(str(error))


def plan_conversion(doc: Any) -> Plan:
    """Try the conversion in a copy of *doc*; `apply` makes the changes."""
    surveyed = {key(f.procedure.name): f for f in survey(doc)}
    outcomes = {name: Outcome(function) for name, function in surveyed.items()}
    functions: dict[str, TranslatedFunction] = {}
    own = _without_block(get_calc_init_script(doc))
    try:
        taken = _defined_names(own)
    except SyntaxError as error:
        raise NotConverted(_("The initialization script of this workbook has an error in line {0}.").format(error.lineno)) from error
    for name, outcome in outcomes.items():
        python = outcome.function.python
        if isinstance(python, Blocker):
            outcome.why_not = python.message()
        else:
            functions[name] = python
    for name in _with_callers({name for name, f in functions.items() if f.name in taken}, functions):
        outcomes[name].why_not = _("The initialization script already defines {0}.").format(functions.pop(name).name)
    if not functions:
        return Plan([*outcomes.values()], {}, own, {})

    _check_script(_init_script(own, functions))
    workbook = _Workbook(doc, surveyed)
    while functions:
        formulas, tried = workbook.try_out(own, functions)
        outcomes.update(tried)
        wrong = {name for name, outcome in tried.items() if outcome.why_not}
        if not wrong:
            break
        for name in _with_callers(wrong, functions):
            outcomes[name].why_not = outcomes[name].why_not or _("It calls a function that gave another answer.")
            del functions[name]
    else:
        formulas = {}  # none is left
    return Plan([*outcomes.values()], formulas, _init_script(own, functions), workbook.cells)


def apply(doc: Any, plan: Plan) -> None:
    """Store the functions in *doc* and change the cells, as one undo step."""
    _store_script(doc, plan.script)
    undo = doc.getUndoManager()
    undo.enterUndoContext(_("Convert VBA functions to Python"))
    try:
        for place, formula in plan.formulas.items():
            _uno_cell(doc, plan.cells[place]).setFormula(formula)
    finally:
        undo.leaveUndoContext()
    doc.calculate()
