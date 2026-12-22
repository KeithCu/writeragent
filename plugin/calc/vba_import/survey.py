# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The VBA functions of an open workbook, the cells that call them, and what stops each one."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, TYPE_CHECKING

from plugin.calc.calc_utils import CELL_FLAG_FORMULA
from plugin.calc.formula_dialect import API_LANGUAGE, GROUP_FUNCTIONS
from plugin.calc.python.formula_locator_cache import iter_range_formula_texts
from plugin.calc.vba_import.nodes import Module, Procedure, key
from plugin.calc.vba_import.parser import parse_module
from plugin.calc.vba_import.scope import Blocker, Project
from plugin.calc.vba_import.translate import TranslatedFunction, translate

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# LibreOffice puts these lines before the text of every imported module, with macros on or off
# (oox/source/ole/vbamodule.cxx, VbaModule::createModule). Line numbers count without them, as in
# Excel's editor.
_IMPORTED_HEADER = "Rem Attribute VBA_ModuleType=VBAModule\nOption VBASupport 1\n"
# The parts of a formula that say where a call and its arguments end. Text, quoted sheet names and
# {1;2|3} are matched first, because they can hold brackets and semicolons of their own. {=F()} is an
# array formula.
_FORMULA_RE = re.compile(r"\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|\{(?!=)(?:\"(?:[^\"]|\"\")*\"|[^\"{}])*\}|(?P<open>(?P<name>(?<![\w.])[^\W\d][\w.]*)?\()|[;)]")


@dataclass(frozen=True)
class CallingCell:
    sheet: str
    column: int
    row: int
    formula: str


@dataclass(frozen=True)
class SurveyedFunction:
    procedure: Procedure
    module: Module
    python: TranslatedFunction | Blocker  # or what stops it
    cells: list[CallingCell]


def read_modules(doc: Any) -> list[Module]:
    """The standard VBA modules of *doc*. Functions in class, sheet and workbook modules cannot be called from cells."""
    modules = []
    libraries = doc.BasicLibraries
    for library_name in libraries.getElementNames():
        if not libraries.isLibraryLoaded(library_name):  # in an .ods file
            libraries.loadLibrary(library_name)
        library = libraries.getByName(library_name)
        for module_name in library.getElementNames():
            text = library.getByName(module_name)
            if text.startswith(_IMPORTED_HEADER):
                modules.append(parse_module(module_name, text[len(_IMPORTED_HEADER) :]))
    return modules


def called_names(formula: str) -> set[str]:
    """``key`` of every function name in *formula*."""
    return {key(match["name"]) for match in _FORMULA_RE.finditer(formula) if match["name"]}


def replace_calls(formula: str, replace: Callable[[str, list[str]], str | None]) -> str:
    """*formula* with ``replace(name, arguments)`` for each call, the inner ones first; None keeps a call."""
    open_calls: list[tuple[str, list[str]]] = [("", [""])]
    position = 0
    for match in _FORMULA_RE.finditer(formula):
        _name, arguments = open_calls[-1]
        arguments[-1] += formula[position : match.start()]
        position = match.end()
        if match["open"]:
            open_calls.append((match["name"] or "", [""]))
        elif match[0] == ";":
            arguments.append("")
        elif match[0] == ")":
            if len(open_calls) == 1:  # one too many, in a cell that shows an error
                return formula
            name, arguments = open_calls.pop()
            new = replace(name, [] if arguments == [""] else arguments) if name else None
            open_calls[-1][1][-1] += f"{name}({';'.join(arguments)})" if new is None else new
        else:
            arguments[-1] += match[0]
    return open_calls[0][1][-1] + formula[position:] if len(open_calls) == 1 else formula


def _formula_cells(doc: Any) -> Iterator[CallingCell]:
    for sheet_name in doc.Sheets.getElementNames():
        sheet = doc.Sheets.getByName(sheet_name)
        ranges = sheet.queryContentCells(CELL_FLAG_FORMULA)
        for index in range(ranges.getCount()):
            for row, column, formula in iter_range_formula_texts(sheet, ranges.getByIndex(index)):
                yield CallingCell(sheet_name, column, row, formula)


def survey(doc: Any) -> list[SurveyedFunction]:
    """Every function in the standard modules of *doc*, in source order."""
    project = Project(read_modules(doc))
    if not project.functions:
        return []
    # A cell never calls a VBA function that has the name of a built-in one, in Excel or in Calc.
    mapper = doc.createInstance("com.sun.star.sheet.FormulaOpCodeMapper")
    built_in = {key(entry.Name) for entry in mapper.getAvailableMappings(API_LANGUAGE, GROUP_FUNCTIONS)}
    cells: dict[str, list[CallingCell]] = {name: [] for name in project.functions}
    callable_names = cells.keys() - built_in
    for cell in _formula_cells(doc):
        for name in callable_names & called_names(cell.formula):
            cells[name].append(cell)
    answers = translate(project)
    return [SurveyedFunction(procedure, module, answers[name], cells[name]) for name, (procedure, module) in project.functions.items()]
