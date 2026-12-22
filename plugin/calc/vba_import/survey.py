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
from plugin.calc.vba_import.scope import Blocker, Project, blockers

if TYPE_CHECKING:
    from collections.abc import Iterator

# LibreOffice puts these lines before the text of every imported module, with macros on or off
# (oox/source/ole/vbamodule.cxx, VbaModule::createModule). Line numbers count without them, as in
# Excel's editor.
_IMPORTED_HEADER = "Rem Attribute VBA_ModuleType=VBAModule\nOption VBASupport 1\n"
# A function name before its bracket; text and quoted sheet names are matched first, and skipped.
_CALL_RE = re.compile(r"\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|(?<![\w.])(?P<name>[^\W\d]\w*)\(")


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
    blockers: list[Blocker]  # empty: the function takes values and returns one
    cells: list[CallingCell]


def read_modules(doc: Any) -> list[Module]:
    """The standard VBA modules of *doc*. Functions in class, sheet and workbook modules cannot be called from cells."""
    modules = []
    libraries = doc.BasicLibraries
    for library_name in libraries.getElementNames():
        library = libraries.getByName(library_name)
        for module_name in library.getElementNames():
            text = library.getByName(module_name)
            if text.startswith(_IMPORTED_HEADER):
                modules.append(parse_module(module_name, text[len(_IMPORTED_HEADER) :]))
    return modules


def called_names(formula: str) -> set[str]:
    """``key`` of every function name in *formula*."""
    return {key(match["name"]) for match in _CALL_RE.finditer(formula) if match["name"]}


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
    found = blockers(project)
    return [SurveyedFunction(procedure, module, found[name], cells[name]) for name, (procedure, module) in project.functions.items()]
