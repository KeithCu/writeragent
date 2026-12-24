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
import re
from typing import Any
import uuid

from com.sun.star.util import NotNumericException

from plugin.calc.address_utils import format_address
from plugin.calc.calc_utils import FORMULA_RESULT_STRING, FORMULA_RESULT_VALUE
from plugin.calc.vba_import.kinds import Kind
from plugin.calc.vba_import.nodes import key
from plugin.calc.vba_import.saved_answers import ERROR, excel_answers
from plugin.calc.vba_import.scope import Blocker
from plugin.calc.vba_import.survey import CallingCell, SurveyedFunction, called_names, replace_calls, survey
from plugin.calc.vba_import.translate import TranslatedFunction, script
from plugin.doc.text_helpers import get_document_path
from plugin.doc.compound_undo import UndoStepOrRollback, add_undo_action
from plugin.framework.errors import best_effort
from plugin.framework.i18n import _
from plugin.framework.scratch_writer import load_scratch_document
from plugin.framework.uno_context import create_property_value, get_ctx, get_desktop
from plugin.scripting.config_limits import configured_python_max_data_cells
from plugin.scripting.document_scripts import get_calc_init_script, is_document_readonly_for_scripts, set_calc_init_script
from plugin.scripting.named_scripts import script_body_hash
from plugin.scripting.session_key import SessionKey, SessionKind
from plugin.scripting.venv_worker import run_code_in_user_venv

Cells = dict[tuple[str, str], CallingCell]  # by sheet name and address
Formulas = dict[tuple[str, str], str]

# The imports of the converted functions, which do no harm to a script that has them too.
_IMPORTS = {("math", None), ("statistics", None), ("writeragent.scripting.vba", "vba")}
_START = "# --- VBA functions, converted by WriterAgent ---"
_END = "# --- end of the VBA functions ---"
_BLOCK_RE = re.compile(rf"\n*{_START}\n.*?{_END}\n?", re.DOTALL)
_CELL_RE = re.compile(r"\s*(?:\$?(?:'(?P<quoted>(?:[^']|'')+)'|(?P<sheet>\w+))\.)?(?P<cell>\$?[A-Z]{1,3}\$?[0-9]+)(?P<end>:\$?[A-Z]{1,3}\$?[0-9]+)?\s*")
# Functions that give a range, also to a function that wants one.
_GIVES_RANGE_RE = re.compile(r"\s*(?:CHOOSE|INDEX|INDIRECT|OFFSET)\s*", re.IGNORECASE)
# What a range name stands for, when that does not depend on the cell that uses the name. Without $ before
# the sheet, the name follows the sheet of that cell, and getReferredCells answers for the name's own
# position (ScNamedRangeObj::getReferredCells, sc/source/ui/unoobj/nameuno.cxx).
# Without quotes the sheet is \w only, as in _CELL_RE. spreadsheet_import.pipeline._ABSOLUTE_RANGE_RE accepts
# more there, so the two cannot share one regex: a name it takes can be one this one leaves alone.
_FIXED_RE = re.compile(r"\$(?:'(?:[^']|'')+'|\w+)\.\$[A-Z]{1,3}\$[0-9]+(?::\$[A-Z]{1,3}\$[0-9]+)?")
# An argument that is a logical value. =PY() gets 1 or 0 for it, and VBA counts True as -1.
_LOGICAL_RE = re.compile(r"\s*(?:TRUE|FALSE|NOT|AND|OR|XOR|EXACT|IS(?:BLANK|ERR|ERROR|EVEN|FORMULA|LOGICAL|NA|NONTEXT|NUMBER|ODD|REF|TEXT))\s*|.*[<>=].*", re.DOTALL | re.IGNORECASE)
_DATE_FORMAT, _LOGICAL_FORMAT = 6, 1024  # com.sun.star.util.NumberFormat: DATE and TIME, to VBA both are dates
_EMPTY_TEXT = 1 << 16  # not in LibreOffice: a formula that gives "", which =PY() takes for a blank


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
    errors: int = 0  # cells that give an error, and gave one before or had no answer
    left: list[str] = field(default_factory=list)  # cells that still call the VBA function


@dataclass(frozen=True)
class Plan:
    outcomes: list[Outcome]
    formulas: Formulas
    script: str  # the whole initialization script
    cells: Cells
    lost: list[str] = field(default_factory=list)  # cells that show an answer now and an error after the change


def _written(answer: object) -> str:
    return _("an error") if answer is ERROR else repr(answer)


def _shown(cell: Any) -> object:
    if cell.getError():
        return ERROR
    return cell.getValue() if cell.FormulaResultType2 == FORMULA_RESULT_VALUE else cell.getString()


def _uno_cell(doc: Any, cell: CallingCell) -> Any:
    return doc.Sheets.getByName(cell.sheet).getCellByPosition(cell.column, cell.row)


def _size(cells: Any) -> int:
    address = cells.getRangeAddress()
    return (address.EndRow - address.StartRow + 1) * (address.EndColumn - address.StartColumn + 1)


def _outermost(argument: str) -> str:
    """*argument* without its texts and what stands in brackets."""
    outside = re.sub(r'"[^"]*"', "", argument)
    while (shorter := re.sub(r"\([^()]*\)", "", outside)) != outside:
        outside = shorter
    return outside


def _hidden_copy(doc: Any) -> Any:
    """Made in memory, because the workbook may be protected with a password."""
    manager = get_ctx().getServiceManager()
    calc = create_property_value("FilterName", "calc8")
    written = manager.createInstance("com.sun.star.io.SequenceOutputStream")
    doc.storeToURL("private:stream", (calc, create_property_value("OutputStream", written)))
    stream = manager.createInstanceWithArguments("com.sun.star.io.SequenceInputStream", (written.getWrittenBytes(),))
    return load_scratch_document(get_desktop(), "private:stream", props=(calc, create_property_value("InputStream", stream)), normal_view=True)


def _same(expected: object, got: object) -> bool:
    if isinstance(expected, float) and isinstance(got, float):
        return abs(expected - got) <= 1e-9 * max(1.0, abs(expected))
    return expected == got


class _Workbook:
    """The cells that call VBA functions, with their answers from before the change."""

    doc: Any
    functions: dict[str, SurveyedFunction]
    called: dict[str, SurveyedFunction]
    cells: Cells
    excel: dict[tuple[str, str], object]  # the answers that Excel saved
    before: dict[tuple[str, str], object]  # what the cells show now
    types: dict[tuple[str, str], int]  # of the cells in an argument, by sheet and argument
    shown: dict[tuple[int, int, int], int]  # of one formula cell, by sheet, column and row
    formatter: Any

    def __init__(self, doc: Any, functions: dict[str, SurveyedFunction]) -> None:
        self.doc = doc
        self.functions = functions
        self.called = {name: f for name, f in functions.items() if f.cells}  # not those with the name of a built-in one
        self.cells = {(c.sheet, format_address(c.column, c.row)): c for f in functions.values() for c in f.cells}
        path = None if doc.isModified() else get_document_path(doc)
        wanted = self.cells.keys()
        self.excel = best_effort(lambda: excel_answers(path, wanted), "read the answers saved in the workbook", {}) if path and path.lower().endswith(".xlsm") else {}
        self.types, self.shown = {}, {}
        self.formatter = get_ctx().getServiceManager().createInstance("com.sun.star.util.NumberFormatter")
        self.formatter.attachNumberFormatsSupplier(doc)
        # An error here often means only that macros are off, so it says nothing about the function.
        self.before = {place: answer for place, cell in self.cells.items() if (answer := _shown(_uno_cell(doc, cell))) is not ERROR}

    def is_fixed(self, cell: CallingCell) -> bool:
        """An array formula ``{=F()}``, or a cell on a protected sheet."""
        return cell.formula.startswith("{") or self.doc.Sheets.getByName(cell.sheet).isProtected()

    def range_name(self, sheet: str, argument: str) -> Any | None:
        """The named range of *sheet* or of the workbook that *argument* names, or None."""
        cleaned = argument.strip()
        for names in (self.doc.Sheets.getByName(sheet).NamedRanges, self.doc.NamedRanges):
            if names.hasByName(cleaned):
                return names.getByName(cleaned)
        return None

    def cells_of(self, sheet: str, argument: str) -> Any | None:
        """The cells that *argument* names: ``A1``, ``Rates.$A$1:$B$9`` or a range name."""
        match = _CELL_RE.fullmatch(argument)
        if match is not None:
            named = match["sheet"] or (match["quoted"] or "").replace("''", "'")
            return self.doc.Sheets.getByName(named or sheet).getCellRangeByName(match["cell"] + (match["end"] or ""))
        name = self.range_name(sheet, argument)
        return name.getReferredCells() if name is not None and _FIXED_RE.fullmatch(name.getContent()) else None

    def is_unsettled(self, sheet: str, argument: str) -> bool:
        """Whether *argument* is a name of cells that `cells_of` does not give, so what they hold is not known."""
        name = self.range_name(sheet, argument)
        return name is not None and name.getReferredCells() is not None and self.cells_of(sheet, argument) is None

    def size(self, sheet: str, argument: str) -> int:
        cells = self.cells_of(sheet, argument)
        return 1 if cells is None else _size(cells)

    def format_types(self, sheet: str, argument: str) -> int:
        """Every type of number format (com.sun.star.util.NumberFormat) that the cells of *argument* have."""
        types = self.types.get((sheet, argument))
        if types is None:
            types = 0
            cells = self.cells_of(sheet, argument)
            if cells is not None:
                formats = self.doc.getNumberFormats()
                ranges = cells.getUniqueCellFormatRanges()
                for index in range(ranges.getCount()):
                    types |= formats.getByKey(ranges.getByIndex(index).NumberFormat).Type
                for part in cells.queryFormulaCells(FORMULA_RESULT_VALUE | FORMULA_RESULT_STRING).getRangeAddresses():
                    for column in range(part.StartColumn, part.EndColumn + 1):
                        for row in range(part.StartRow, part.EndRow + 1):
                            types |= self.shown_type(part.Sheet, column, row)
            self.types[sheet, argument] = types
        return types

    def shown_type(self, sheet: int, column: int, row: int) -> int:
        """The type that a formula shows: without a format of its own it shows TRUE, or a date, where the answer is one."""
        found = self.shown.get((sheet, column, row))
        if found is None:
            text = self.doc.Sheets.getByIndex(sheet).getCellByPosition(column, row).getString()
            try:
                found = self.doc.getNumberFormats().getByKey(self.formatter.detectNumberFormat(0, text)).Type if text else _EMPTY_TEXT
            except NotNumericException:
                found = 0
            self.shown[sheet, column, row] = found
        return found

    def has_format(self, sheet: str, argument: str, format_type: int) -> bool:
        return bool(self.format_types(sheet, argument) & format_type)

    def is_range(self, sheet: str, argument: str) -> bool:
        """Whether *argument* is a range that ``=PY()`` takes, and not a value."""
        cells = self.cells_of(sheet, argument)
        if cells is None:
            return _GIVES_RANGE_RE.fullmatch(_outermost(argument)) is not None
        return not self.has_format(sheet, argument, _EMPTY_TEXT)

    def is_logical(self, sheet: str, argument: str) -> bool:
        return _LOGICAL_RE.fullmatch(_outermost(argument)) is not None or self.has_format(sheet, argument, _LOGICAL_FORMAT)

    def new_formula(self, place: tuple[str, str], functions: dict[str, TranslatedFunction]) -> str | None:
        """The formula with ``=PY()`` for the calls of *functions*; None when it has to stay as it is."""
        cell = self.cells[place]
        limit = configured_python_max_data_cells()  # for all the arguments of one =PY()
        stays = False

        def replace(name: str, arguments: list[str]) -> str | None:
            nonlocal stays
            function = functions.get(key(name))
            if function is None:
                return None
            if sum(self.size(cell.sheet, argument) for argument in arguments) > limit:
                stays = True
                return None
            for argument, kind in zip(arguments, function.arguments, strict=False):
                stays |= not argument.strip() or self.is_unsettled(cell.sheet, argument)
                stays |= kind is not Kind.FLAG and self.is_logical(cell.sheet, argument)
                stays |= kind in (Kind.TEXT, Kind.ANY, Kind.RANGE) and self.has_format(cell.sheet, argument, _DATE_FORMAT)
                if kind in (Kind.RANGE, Kind.NUMBER_RANGE):
                    stays |= not self.is_range(cell.sheet, argument)
                else:  # of =FEE(A1:A9) and =FEE(A:A), Excel takes the cell in the row of the formula
                    stays |= ":" in _outermost(argument) or self.size(cell.sheet, argument) > 1
            stays |= not function.required <= len(arguments) <= len(function.arguments)
            values = ["data"] if len(arguments) == 1 else [f"data[{i}]" for i in range(len(arguments))]
            data = [self.with_blank(cell.sheet, argument.strip(), kind) for argument, kind in zip(arguments, function.arguments, strict=False)]
            return f'PY("{function.name}({", ".join(values)})"{"".join("; " + argument for argument in data)})'

        # A cell that also calls a function that stays VBA would be an error while macros are off.
        if self.is_fixed(cell) or called_names(cell.formula) & self.called.keys() - functions.keys():
            return None
        formula = replace_calls(cell.formula, replace)
        return None if stays or formula == cell.formula else formula

    def with_blank(self, sheet: str, argument: str, kind: Kind) -> str:
        """An empty cell arrives in =PY() as 0, and as a blank when it is written ``A1:A1``. As text the two differ."""
        cells = self.cells_of(sheet, argument) if kind in (Kind.TEXT, Kind.ANY, Kind.RANGE, Kind.NUMBER_RANGE) else None
        match = _CELL_RE.fullmatch(argument)
        if cells is None or _size(cells) > 1 or (match is not None and match["end"]):
            return argument
        return f"{argument}:{argument if match is None else match['cell']}"

    def expected(self, place: tuple[str, str]) -> object:
        return self.excel.get(place, self.before.get(place))

    def try_out(self, script_code: str, functions: dict[str, TranslatedFunction]) -> tuple[Formulas, dict[str, Outcome]]:
        """The new formulas, and how their answers in a copy of the workbook compare."""
        formulas = {place: formula for place in self.cells if (formula := self.new_formula(place, functions)) is not None}
        outcomes = {name: Outcome(self.functions[name]) for name in functions}
        copy = _hidden_copy(self.doc)
        try:
            _store_script(copy, script_code)
            for place, cell in self.cells.items():
                if place in formulas:
                    _uno_cell(copy, cell).setFormula(formulas[place])
                elif (answer := self.expected(place)) not in (None, ERROR) and not self.is_fixed(cell):  # macros are off in the copy
                    _uno_cell(copy, cell).setDataArray(((answer,),))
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

    def lost(self, formulas: Formulas) -> list[str]:
        """The cells that keep calling VBA with macros off, show an answer, and use a cell that *formulas* changes."""
        kept = [place for place, cell in self.cells.items() if place in self.before and place not in formulas and not self.is_fixed(cell)]
        if self.doc.AllowMacroExecution or not kept:
            return []
        copy = _hidden_copy(self.doc)
        try:
            for place in formulas:
                _uno_cell(copy, self.cells[place]).setDataArray(((0.0 if (answer := self.expected(place)) in (None, ERROR) else answer,),))
            copy.calculateAll()
            kept = [place for place in kept if _shown(_uno_cell(copy, self.cells[place])) is ERROR]  # not IF(FALSE();F(1);0)
            for place in kept:
                # A random number that changes only when a cell that the formula uses is calculated.
                used = replace_calls(self.cells[place].formula, lambda name, arguments: f"COUNTA({';'.join(['0', *arguments])})" if key(name) in self.called else None)
                _uno_cell(copy, self.cells[place]).setFormula(f"=RAND.NV()+0*ISERROR({used[1:]})")
            copy.calculate()
            before = {place: _uno_cell(copy, self.cells[place]).getValue() for place in kept}
            for place in formulas:
                _uno_cell(copy, self.cells[place]).setValue(0)
            copy.calculate()
            return [".".join(place) for place in kept if _uno_cell(copy, self.cells[place]).getValue() != before[place]]
        finally:
            copy.close(True)

    def compare(self, place: tuple[str, str], got: object, outcome: Outcome) -> None:
        expected = self.expected(place)
        if got is ERROR and expected in (None, ERROR):
            outcome.errors += 1
        elif expected is None:
            outcome.unchecked += 1
        elif not _same(expected, got):
            outcome.why_not = outcome.why_not or _("{0} gave {1} instead of {2}.").format(".".join(place), _written(got), _written(expected))
        elif place in self.excel:
            outcome.from_excel += 1
        else:
            outcome.as_before += 1


def _defined_names(*nodes: ast.AST) -> set[str]:
    """The names that these statements define for the whole script."""
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.ImportFrom):
            names |= {alias.asname or alias.name for alias in node.names}
        elif isinstance(node, ast.alias):
            names |= {node.asname or node.name} if (node.name, node.asname) not in _IMPORTS else set()
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.comprehension):  # the names after its "for" exist only inside it
            names |= _defined_names(node.iter, *node.ifs)
        else:
            names |= _defined_names(*ast.iter_child_nodes(node))
    return names


def _new_script(code: str, functions: dict[str, TranslatedFunction]) -> str:
    """The initialization script *code* with *functions* in its block, in place of those with the same name.

    What else the block holds comes from an earlier conversion, and cells may call it. The block stays where
    it is, because the lines after it may use its functions.
    """
    new = script([*functions.values()])
    names, lines = _defined_names(ast.parse(new)), new.splitlines()
    before, after = code.strip("\n"), ""
    if old := _BLOCK_RE.search(code):
        before, after = code[: old.start()], code[old.end() :].strip("\n")
        changed: set[str] = set()  # constants with another value than before
        for node in ast.parse(old[0]).body:
            text = str(ast.get_source_segment(old[0], node))
            if text in lines:
                continue
            if not _defined_names(node) & names:
                new += f"\n\n{text}\n"
                if used := changed & {part.id for part in ast.walk(node) if isinstance(part, ast.Name)}:
                    raise NotConverted(_("{0} from an earlier conversion needs another value of {1}.").format(getattr(node, "name", text), ", ".join(sorted(used))))
            elif isinstance(node, ast.Assign):
                changed |= _defined_names(node)
    return "\n\n".join(part for part in (before, f"\n{_START}\n{new}{_END}\n", after and f"{after}\n") if part).lstrip("\n")


def _with_callers(names: set[str], functions: dict[str, TranslatedFunction]) -> set[str]:
    """*names* and every function that calls one of them, through any number of calls."""
    while more := {name for name, function in functions.items() if name not in names and names & set(function.calls)}:
        names = names | more
    return names


def _without_block(code: str) -> str:
    return _BLOCK_RE.sub("\n", code).strip("\n")


def _check_script(code: str) -> None:
    """Run the script in a session of its own: a broken one would break every =PY() cell in the workbook."""
    answer = run_code_in_user_venv("0", init_script=code, init_session_id=SessionKey(SessionKind.ISOLATED, f"vba-check-{uuid.uuid4()}").wire(), init_script_hash=script_body_hash(code), python_tool_domain="")
    if answer.get("status") != "ok":
        raise NotConverted(_("Python could not run the converted functions: {0}").format(answer.get("message") or answer.get("error")))


def _store_script(doc: Any, code: str) -> None:
    error = set_calc_init_script(doc, code)
    if error is not None:
        raise NotConverted(str(error))


def plan_conversion(doc: Any) -> Plan:
    """Try the conversion in a copy of *doc*; `apply` makes the changes."""
    if is_document_readonly_for_scripts(doc):
        raise NotConverted(_("This workbook is read-only."))
    first_day = doc.getNumberFormatSettings().getPropertyValue("NullDate")
    if (first_day.Year, first_day.Month, first_day.Day) != (1899, 12, 30):
        raise NotConverted(_("This workbook counts dates from {0}, and VBA from 1899-12-30.").format(f"{first_day.Year}-{first_day.Month:02}-{first_day.Day:02}"))
    surveyed = {key(f.procedure.name): f for f in survey(doc)}
    outcomes = {name: Outcome(function) for name, function in surveyed.items()}
    functions: dict[str, TranslatedFunction] = {}
    code = get_calc_init_script(doc)
    try:
        taken = _defined_names(ast.parse(_without_block(code)))
    except SyntaxError as error:
        raise NotConverted(_("The initialization script of this workbook has an error in line {0}.").format(error.lineno)) from error
    clashes = {}
    for name, outcome in outcomes.items():
        python = outcome.function.python
        if isinstance(python, Blocker):
            outcome.why_not = python.message()
        else:
            functions[name] = python
            code_of_one = ast.parse(script([python]))
            imported = {alias.asname or alias.name for alias in ast.walk(code_of_one) if isinstance(alias, ast.alias)}
            clashes[name] = ", ".join(sorted((_defined_names(code_of_one) | imported) & taken))
    for name in _with_callers({name for name, names in clashes.items() if names}, functions):
        outcomes[name].why_not = _("The initialization script already defines {0}.").format(clashes[name]) if clashes[name] else _("It calls a function that stays VBA.")
        del functions[name]
    workbook = _Workbook(doc, surveyed)
    while functions:
        new = _new_script(code, functions)
        _check_script(new)
        formulas, tried = workbook.try_out(new, functions)
        outcomes.update(tried)
        wrong = {name for name, outcome in tried.items() if outcome.why_not}
        if not wrong:
            return Plan([*outcomes.values()], formulas, new, workbook.cells, workbook.lost(formulas))
        for name in _with_callers(wrong, functions):
            outcomes[name].why_not = outcomes[name].why_not or _("It calls a function that gave another answer.")
            del functions[name]
    return Plan([*outcomes.values()], {}, code, {})


def apply(doc: Any, plan: Plan) -> None:
    """Store the functions in *doc* and change the cells, as one undo step."""
    before = get_calc_init_script(doc)

    def swap(old: str, new: str) -> None:
        if get_calc_init_script(doc) == old:  # not edited since
            set_calc_init_script(doc, new)

    title = _("Convert VBA functions to Python")
    with UndoStepOrRollback(doc, title, what="this conversion"):
        _store_script(doc, plan.script)
        add_undo_action(doc.getUndoManager(), title, lambda: swap(plan.script, before), lambda: swap(before, plan.script))
        for place, formula in plan.formulas.items():
            _uno_cell(doc, plan.cells[place]).setFormula(formula)
    doc.calculate()
