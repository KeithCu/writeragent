# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate Calc formulas to ``=PY()`` Python source via vendored AST."""

from __future__ import annotations
import ast
import math
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

from plugin.contrib.calc_formula_parser import FunctionNode, OperandNode, OperatorNode, RangeNode, parse_formula
from plugin.calc.spreadsheet_import.models import ReportCode, TranslationResult
from plugin.calc.spreadsheet_import.preprocess import normalize_lo_formula_for_parse
from plugin.calc.spreadsheet_import.table_refs import has_table_item
from plugin.calc.address_utils import (
    axis_range_bounds,
    canonical_absolute,
    index_to_column,
    parse_address,
    parse_range_string,
    split_sheet_prefix,
)
from plugin.scripting.venv.number_format import EN_US, UnsupportedFormat, format_value


class TranslationError(ValueError):
    """Formula translation failure. ``reason`` is a ``models.ReportCode``.

    Translation raises ``UNSUPPORTED_FUNCTION`` for unsupported functions and
    references, ``UNSUPPORTED_ARITY`` for a wrong argument count or an omitted
    argument, and ``PARSE_ERROR`` for formulas the parser or codegen cannot read.
    """

    def __init__(self, reason: ReportCode, message: str) -> None:
        super().__init__(message)
        self.reason: ReportCode = reason
        self.function: str = ""  # the innermost function being translated


def _range_key(ref: str) -> str:
    """What makes two references the same argument: A1 and $A$1 differ, since they part when the formula is copied."""
    return canonical_absolute(ref).casefold()


# A single-cell address: an optional sheet prefix and the cell itself.
_CELL_PART_RE = re.compile(r"^(.*[.!])?(\$?[A-Za-z]{1,3}\$?\d+)$")


class _CodegenState:
    def __init__(
        self,
        cell_addr: str,
        names: Mapping[str, str] | None = None,
        text_cells: Collection[str] = (),
        sheet_name: str = "",
    ) -> None:
        self.cell_addr: str = cell_addr
        # Cells of the formula's own sheet that hold text now, as "A1".
        self.text_cells: Collection[str] = text_cells
        # Name of the formula's own sheet, so a self-qualified ref like Sheet1.B1 matches text_cells.
        self.sheet_name: str = sheet_name
        # Named ranges by upper-case name -> absolute address ("$Sheet1.$A$1:$A$9"), when known.
        self.names: Mapping[str, str] = names or {}
        # Map _range_key(plain range) -> index in data array.
        # LibreOffice sheet names are case-insensitive: dedupe data_ranges with
        # _range_key() after _split_trim_ref while keeping the first-seen
        # canonical_absolute() address for emission.
        self._ranges: dict[str, int] = {}
        self._range_names: list[str] = []
        # The formula's top node: its value is the cell's result, so an error value may stand.
        self.root: Any = None
        # _range_key of every range the emitted code reads (an intersected range is not read).
        self.used: set[str] = set()
        # Names of the functions whose arguments are being emitted, outermost first.
        self.func_stack: list[str] = []
        # Cells whose ISBLANK() Calc passes as an extra argument after the ranges, by _range_key.
        self._flags: dict[str, int] = {}
        self._flag_names: list[str] = []

    def add_flag(self, addr: str) -> int:
        plain, _mode = _split_trim_ref(addr)
        key = _range_key(plain)
        if key not in self._flags:
            self._flags[key] = len(self._flags)
            self._flag_names.append(canonical_absolute(plain))
        return self._flags[key]

    def blank_flag(self, addr: str) -> str:
        """The data argument that holds Calc's ISBLANK() of the one cell *addr*."""
        pos = self.add_flag(addr)
        total = len(self._ranges) + len(self._flags)
        return "data" if total == 1 else f"data[{len(self._ranges) + pos}]"

    @property
    def flag_names(self) -> list[str]:
        return list(self._flag_names)

    def add_range(self, addr: str) -> tuple[int, int]:
        plain, mode = _split_trim_ref(addr)
        key = _range_key(plain)
        if key not in self._ranges:
            self._ranges[key] = len(self._ranges)
            self._range_names.append(canonical_absolute(plain))
        return self._ranges[key], mode

    def cell_range_expr(self, addr: str) -> str:
        """The one cell *addr* passed to =PY() as the one-cell range A1:A1.

        Calc passes an empty single cell to an add-in as 0, but an empty cell of a range as an
        empty value, which arrives as None. A ="" cell arrives as None either way.
        """
        plain, _mode = _split_trim_ref(addr)
        m = _CELL_PART_RE.match(plain)
        if m is None:
            raise TranslationError("UNSUPPORTED_FUNCTION", f"cannot pass {addr} as a one-cell range")
        return self.ref_expr(f"{m.group(1) or ''}{m.group(2)}:{m.group(2)}")

    @property
    def data_ranges(self) -> list[str]:
        return list(self._range_names) + [f"ISBLANK({name})" for name in self._flag_names]

    def ref_expr(self, addr: str) -> str:
        idx, mode = self.add_range(addr)
        self.used.add(_range_key(_split_trim_ref(addr)[0]))
        expr = "data" if len(self._ranges) + len(self._flags) == 1 else f"data[{idx}]"
        # calc.trimrange returns a plain list; dtype='object' gives elementwise
        # operators while keeping cell types (bare np.asarray would stringify a
        # header-plus-numbers grid; interior blanks still raise TypeError under *).
        return f"np.asarray(calc.trimrange({expr}, {mode}, {mode}), dtype='object')" if mode else expr


def _emit_operand(node: OperandNode) -> str:
    text = str(node.tvalue)
    upper = text.upper()
    if node.tsubtype == "text":
        return repr(text)
    if node.tsubtype == "none":
        raise TranslationError("UNSUPPORTED_ARITY", "omitted argument")
    if node.tsubtype == "error":
        raise TranslationError("PARSE_ERROR", "error literal")
    # Logical tokens are TRUE/FALSE. Any other logical value stays False.
    if node.tsubtype == "logical" or upper in ("TRUE", "FALSE"):
        return "True" if upper == "TRUE" else "False"
    try:
        val = float(text)
    except ValueError:
        return repr(text)
    return _number_code(val)


def _number_code(val: float) -> str:
    """Python source for the number *val*; a whole number has no ".0".

    A literal too large for a double, such as 1E400, reads as infinity. str() spells that
    "inf", which is not a name in the =PY() sandbox, so the formula stays native.
    """
    if not math.isfinite(val):
        raise TranslationError("PARSE_ERROR", "number literal too large for a double")
    return str(int(val)) if val == int(val) and abs(val) < 1e15 else str(val)


def _emit_expr(node: Any, state: _CodegenState) -> str:
    if isinstance(node, RangeNode):
        return state.ref_expr(node.address)
    if isinstance(node, OperandNode):
        return _emit_operand(node)
    if isinstance(node, OperatorNode):
        return _emit_operator(node, state)
    if isinstance(node, FunctionNode):
        try:
            return _emit_function(node, state)
        except TranslationError as exc:
            name = str(node.tvalue).upper().removeprefix("_XLFN.").removeprefix(_ANALYSIS_ADDIN_PREFIX)
            exc.function = exc.function or ("{…}" if name == "ARRAY" else name)
            raise
    raise TranslationError("PARSE_ERROR", f"unknown node {type(node)}")


_ARITHMETIC_OPS = frozenset({"+", "-", "*", "/", "^"})
_COMPARISON_OPS = frozenset({"=", "<>", "<", ">", "<=", ">="})
# Functions whose emitted code returns a Python or NumPy boolean (or a boolean array).
_LOGICAL_FUNCTIONS = frozenset({
    "AND", "OR", "XOR", "NOT", "EXACT",
    "ISBLANK", "ISERR", "ISERROR", "ISEVEN", "ISFORMULA", "ISLOGICAL", "ISNA",
    "ISNONTEXT", "ISNUMBER", "ISODD", "ISREF", "ISTEXT",
})


# Helpers that return a Calc error as a value (token or NaN) instead of a bool.
_ERROR_VALUED_LOGICAL = frozenset({"AND", "OR", "XOR"})


def _is_logical_node(node: Any) -> bool:
    if isinstance(node, OperatorNode):
        return node.ttype == "operator-infix" and node.tvalue in _COMPARISON_OPS
    if isinstance(node, FunctionNode):
        return str(node.tvalue).upper().replace("_XLFN.", "") in _LOGICAL_FUNCTIONS
    return False


# A single empty cell reaches =PY() as 0, so Python cannot tell it from a 0 or from "". Where
# that matters (ISNUMBER, text arguments, &, a comparison with "") the cell is passed as the
# one-cell range A1:A1, whose empty cell arrives as None (see _blank_cell). ISBLANK of one cell
# passes Calc's own ISBLANK(A1). A named single cell keeps the native formula.
_SINGLE_CELL_BLANK_TESTS = frozenset({"ISBLANK", "ISNONTEXT", "ISNUMBER", "ISTEXT"})
# Text arguments of text functions, by position (None: every argument). A logical value there
# is the number 1 or 0. CONCAT and CONCATENATE join like &, so a single cell among their
# arguments keeps the native formula, as it does for & (a blank would join as "0").
_JOIN_FUNCTIONS = frozenset({"CONCAT", "CONCATENATE"})
_TEXT_ARGS: dict[str, tuple[int, ...] | None] = {
    "LEFT": (0,), "RIGHT": (0,), "MID": (0,), "LEN": (0,), "LOWER": (0,), "UPPER": (0,),
    "PROPER": (0,), "TRIM": (0,), "SUBSTITUTE": (0, 1, 2), "REPLACE": (0, 3), "FIND": (0, 1),
    "SEARCH": (0, 1), "REPT": (0,), "EXACT": (0, 1), "T": (0,), "TEXTJOIN": (0,),
    "CONCAT": None, "CONCATENATE": None,
}
# IS* functions that take one cell and are applied to every cell of a range argument.
_CELLWISE_IS = frozenset({"ISBLANK", "ISLOGICAL", "ISNONTEXT", "ISNUMBER", "ISTEXT"})
# SUMX2MY2 and SUMX2PY2 skip a pair when either cell is empty; SUMXMY2 counts an empty cell as 0.
_SUMX_NUMBERS_ONLY = frozenset({"SUMX2MY2", "SUMX2PY2"})
# SUM and PRODUCT read their arguments alike (IterateParameters, interpr6.cxx): a reference adds
# its numbers and skips text, a computed TRUE is 1 and computed text is #VALUE!.
_SUM_LIKE = frozenset({"SUM", "PRODUCT"})
# Functions where an empty single cell must not count as 0: the cell is passed as A1:A1.
# PRODUCT(A1;2) is 2, COUNT(A1) is 0, and COUNTBLANK(A1) is 1 when A1 is empty.
# The *A functions read a referenced cell's text as 0 but a direct text by the document's conversion
# setting, so a single cell is passed as a range for the helper to tell them apart.
_A_FUNCTIONS = frozenset({"AVERAGEA", "MAXA", "MINA", "STDEVA", "STDEVPA", "VARA", "VARPA"})
_CELL_AS_RANGE = frozenset({"PRODUCT", "COUNT", "COUNTA", "COUNTBLANK"}) | _A_FUNCTIONS
# COUNT and COUNTA skip, or count, an argument whose computation fails: COUNT(1/0;2) is 1 and
# COUNTA(1/0) is 1. A computed argument is passed as a function so its error can be caught.
_COUNT_FUNCTIONS = frozenset({"COUNT", "COUNTA"})
_SUMX_FUNCTIONS = _SUMX_NUMBERS_ONLY | {"SUMXMY2"}


_CELL_ADDRESS_RE = re.compile(r"[A-Za-z]{1,3}[0-9]+")


def _ref_kind(node: Any) -> str | None:
    """"cell", "range" or "name" for a reference node, None for anything else.

    A name (a named range) may cover one cell or many, so it counts as both.
    """
    if not isinstance(node, RangeNode):
        return None
    # A trimmed reference (A1:.A10) would read as sheet "A1:" and cell A10 without this.
    plain, _mode = _split_trim_ref(str(node.address))
    _sheet, local = split_sheet_prefix(plain)
    local = local.replace("$", "")
    if ":" in local:
        return "range"
    return "cell" if _CELL_ADDRESS_RE.fullmatch(local) else "name"


def _may_be_single_cell(node: Any) -> bool:
    return _ref_kind(node) in ("cell", "name")


def _may_be_range(node: Any) -> bool:
    return _ref_kind(node) in ("range", "name")


def _computes_from_range(node: Any) -> bool:
    """True for a computed argument that reads a multi-cell range, a name or a reference function
    somewhere inside, such as A1:A6>0, ABS(A1:A3) or INDEX(A1:A2;1).

    Outside an array formula Calc intersects such a range with the formula's row, and COUNTA counts
    an empty cell that INDEX returns as nothing; a single cell (A1*2) reads the same in Python.
    """
    children: list[Any]
    if isinstance(node, OperatorNode):
        children = [node.left, node.right]
    elif isinstance(node, FunctionNode):
        if str(node.tvalue).upper().replace("_XLFN.", "") in _REFERENCE_FUNCTIONS:
            return True
        children = list(node.args or [])
    else:
        return False
    return any(_may_be_range(c) or _computes_from_range(c) for c in children if c is not None)


def _is_text_literal(node: Any) -> bool:
    return isinstance(node, OperandNode) and node.tsubtype == "text"


def _is_error_spelled_text(node: Any) -> bool:
    """A quoted text such as "#N/A", " #N/A" or "err:502": helpers such as calc.compare and
    calc.py_str treat an error-spelled string as that error, so it goes in calc.literal_text."""
    if not _is_text_literal(node):
        return False
    stripped = str(node.tvalue).strip()
    return stripped.startswith("#") or stripped.lower().startswith("err:")


def _wrap_error_spelled_text(expr: str, node: Any) -> str:
    """Wrap a quoted error-spelled text in calc.literal_text so helpers read it as text."""
    return f"calc.literal_text({expr})" if _is_error_spelled_text(node) else expr


def _is_empty_text(node: Any) -> bool:
    return isinstance(node, OperandNode) and node.tsubtype == "text" and str(node.tvalue) == ""


# An error in a cell or range argument makes =PY() return that error (Err:504 for a range)
# before any Python runs. ISERROR, ISERR and ISNA exist to test a reference for an error, and
# IFERROR and IFNA to replace its error, so a direct reference passed to them (the first
# argument of IFERROR and IFNA) keeps the native formula. An error that the formula itself
# computes, as in IFERROR(A1/B1;0) or IFERROR(VLOOKUP(...);""), still reaches the helper.
_ERROR_INPUT_FUNCTIONS = frozenset({"ISERR", "ISERROR", "ISNA"})
_ERROR_FALLBACK_FUNCTIONS = frozenset({"IFERROR", "IFNA"})
# What ISERROR, ISERR and ISNA give for an error raised while their argument is computed
# (ZeroDivisionError and the like are never #N/A).
_RAISED_ERROR_TESTS = frozenset({"ISERROR", "ISERR", "ISNA"})


def _error_input_ref(name: str, args: list[Any]) -> bool:
    if name in _ERROR_INPUT_FUNCTIONS:
        return any(isinstance(arg, RangeNode) for arg in args)
    return name in _ERROR_FALLBACK_FUNCTIONS and bool(args) and isinstance(args[0], RangeNode)


# A formula that would pass Calc's ISBLANK of more single cells than this keeps its native
# formula, so a converted =PY() stays readable.
_MAX_BLANK_FLAGS = 3


def _check_sumx_single_cells(node: Any, what: str) -> None:
    """Keep a function where an empty cell must not count as 0 (SUMX2MY2, SUMX2PY2, PRODUCT,
    COUNT, COUNTA, COUNTBLANK) native when a named range, which may be one empty cell, is an operand, and when
    a single cell is chosen by IF or CHOOSE, which passes it as the cell."""
    if _ref_kind(node) == "name":
        raise _blank_test_error(what)
    if isinstance(node, FunctionNode) and str(node.tvalue).upper() in ("IF", "CHOOSE"):
        branches = list(node.args or [])[_BRANCH_ARGS[str(node.tvalue).upper()]]
        if any(_ref_kind(b) in ("cell", "name") for b in branches if b is not None):
            raise _blank_test_error(what)
        for b in branches:
            if b is not None:
                _check_sumx_single_cells(b, what)


def _blank_cell(node: Any, state: _CodegenState) -> str:
    """Code for a one-cell reference where an empty cell must not read as 0 (a text argument, &,
    a comparison with ""): the cell is passed as A1:A1, so an empty cell arrives as None. A cell
    holding ="" arrives as None too, which these uses treat alike."""
    return state.cell_range_expr(node.address)


def _blank_test_error(what: str) -> TranslationError:
    return TranslationError("UNSUPPORTED_FUNCTION", f"{what} on a single cell stays native (an empty cell arrives as 0)")


def _emit_number_operand(node: Any, state: _CodegenState) -> str:
    """Emit an operand of + - * / ^ or a sign, turning a logical result into 1.0 or 0.0.

    Calc arithmetic treats TRUE as 1 and FALSE as 0, so (A1>1)+(B1>1) counts the true
    conditions and --(A1:A5>0) turns them into numbers. NumPy does not: bool + bool is
    a logical OR (True + True is True, not 2) and unary minus on a bool array raises
    TypeError. Multiplying by 1.0 gives Calc's numbers for a scalar and for an array.
    """
    expr = _emit_expr(node, state)
    if _may_be_range(node):
        # CalcRange arithmetic makes a blank NaN; Calc counts it as 0.
        return f"calc.arith_cells({expr})"
    if _holds_text(node, state):
        # Calc reads the number in a text, so "5"*2 is 10; Python repeats it, "55".
        # number raises #VALUE! for other text; ISNUMBER(--A1) and the like take the error as a value.
        return f"calc.num({expr}, 1)" if state.func_stack and state.func_stack[-1] in _TYPE_TESTS else f"calc.number({expr})"
    return f"({expr} * 1.0)" if _is_logical_node(node) else expr


_TYPE_TESTS = frozenset({"ISNUMBER", "ISTEXT", "ISNONTEXT", "ISLOGICAL", "TYPE"})


def _holds_text(node: Any, state: _CodegenState) -> bool:
    """True for a text literal, a joined text, a function that returns text, a single cell that
    holds text when the sheet is imported (a cell of another sheet is not looked up), and an IF or
    CHOOSE with such a branch."""
    if isinstance(node, OperatorNode):
        return node.tvalue == "&"
    if isinstance(node, FunctionNode):
        name = str(node.tvalue).upper().replace("_XLFN.", "")
        if name in _BRANCH_ARGS:
            return any(_holds_text(branch, state) for branch in list(node.args or [])[_BRANCH_ARGS[name]])
        return name in _TEXT_RESULT_FUNCTIONS
    if _ref_kind(node) == "cell":
        sheet, local = split_sheet_prefix(str(node.address))
        if sheet is not None and sheet.casefold() != state.sheet_name.casefold():
            return False
        return local.replace("$", "").upper() in state.text_cells
    return _is_text_literal(node)


def _emit_operator(node: OperatorNode, state: _CodegenState) -> str:
    if node.ttype == "operator-prefix":
        rhs = _emit_number_operand(node.right, state)
        if node.tvalue == "-":
            return f"(-{rhs})"
        if node.tvalue == "+":
            return rhs
        raise TranslationError("PARSE_ERROR", "unsupported prefix op")
    if node.ttype == "operator-postfix":
        # Postfix % binds tighter than ^ and * / (check -50% and 2^50%). A number literal
        # folds to its value; other operands emit (expr / 100), parenthesized, matching Calc
        # (ScInterpreter::ScPercentSign, interpr1.cxx): 57 / 100 is 0.57, and 57 * 0.01 is not.
        # The parser builds a postfix operator node; rejecting that node drops a legal formula.
        if node.tvalue == "%":
            if isinstance(node.left, OperandNode) and node.left.tsubtype == "number":
                return _number_code(float(str(node.left.tvalue)) / 100)
            expr = _emit_number_operand(node.left, state)
            return f"({expr} / 100)"
        raise TranslationError("PARSE_ERROR", f"unsupported postfix op {node.tvalue}")
    if node.ttype != "operator-infix":
        raise TranslationError("PARSE_ERROR", "unsupported operator type")
    op = node.tvalue
    if op not in _ARITHMETIC_OPS | _COMPARISON_OPS | {"&"}:
        # A range operator such as the intersection (a space or !) stays in Calc.
        raise TranslationError("PARSE_ERROR", f"unsupported operator {op!r}")
    if op == "&":
        return _emit_join(_join_operands(node), state)
    blank_sides: tuple[bool, bool] = (False, False)
    if op in _COMPARISON_OPS and (
        (_may_be_single_cell(node.left) and _is_empty_text(node.right))
        or (_may_be_single_cell(node.right) and _is_empty_text(node.left))
    ):
        if _ref_kind(node.left) == "name" or _ref_kind(node.right) == "name":
            raise _blank_test_error('a comparison with ""')
        blank_sides = (_ref_kind(node.left) == "cell", _ref_kind(node.right) == "cell")
    if op in _ARITHMETIC_OPS:
        left = _emit_number_operand(node.left, state)
        right = _emit_number_operand(node.right, state)
    else:
        left = _blank_cell(node.left, state) if blank_sides[0] else _emit_compared(node.left, state)
        right = _blank_cell(node.right, state) if blank_sides[1] else _emit_compared(node.right, state)
    if op == "^":
        if _may_be_range(node.left) or _may_be_range(node.right):
            # IEEE pow turns a #VALUE! cell into 1 for x^0 and 1^x.
            return f"calc.power_cells({left}, {right})"
        # Calc's power works on doubles (ScPow, interpr5.cxx); Python ints and int64 arrays
        # either overflow or are refused by NumPy functions.
        try:
            right = str(float(ast.literal_eval(right)))
        except ValueError:
            right = f"({right} * 1.0)"
        return f"({left} ** {right})"
    if op in _COMPARISON_OPS and (
        _may_be_range(node.left) or _may_be_range(node.right) or _holds_text(node.left, state) or _holds_text(node.right, state)
        # calc.num gives a type test its error as NaN, and NaN < 2 is a plain False.
        or (state.func_stack and state.func_stack[-1] in _TYPE_TESTS and "calc.num(" in left + right)
    ):
        if any(blank_sides) and op in ("=", "<>"):
            # One cell against "": an empty cell and a ="" cell both arrive as None in A1:A1.
            cell = left if blank_sides[0] else right
            return f"calc.is_empty({cell})" if op == "=" else f"(not calc.is_empty({cell}))"
        left, right = _wrap_error_spelled_text(left, node.left), _wrap_error_spelled_text(right, node.right)
        # Calc compares a blank as 0 or "", text without case, and any number as less than any text; NumPy sees None or NaN, and Python raises for 5 < "X".
        return f"calc.{_COMPARE_HELPERS[op]}({left}, {right})"
    if op == "=":
        return f"({left} == {right})"
    if op == "<>":
        return f"({left} != {right})"
    return f"({left} {op} {right})"


# calc.compare under the name of each sign.
_COMPARE_HELPERS = {"=": "eq", "<>": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}


def _emit_compared(node: Any, state: _CodegenState) -> str:
    """One side of a comparison. A function that returns one of its branches is emitted inside "=",
    so a quoted "#N/A" branch is marked as text (see _needs_literal_text)."""
    if isinstance(node, FunctionNode) and str(node.tvalue).upper().replace("_XLFN.", "") in _BRANCH_ARGS:
        state.func_stack.append("=")
        try:
            return _emit_expr(node, state)
        finally:
            state.func_stack.pop()
    return _emit_expr(node, state)


def _is_computed_comparison(node: Any) -> bool:
    """A comparison with a computed side, such as VLOOKUP(...)="x", whose result can be an error."""
    return (
        isinstance(node, OperatorNode)
        and node.tvalue in _COMPARISON_OPS
        and any(isinstance(side, (FunctionNode, OperatorNode)) for side in (node.left, node.right))
    )


def _join_operands(node: Any) -> list[Any]:
    """The operands of a run of &, left to right: A1&(B1&" ")&C1 has four."""
    if isinstance(node, OperatorNode) and node.ttype == "operator-infix" and node.tvalue == "&":
        return _join_operands(node.left) + _join_operands(node.right)
    return [node]


def _emit_join(nodes: list[Any], state: _CodegenState) -> str:
    """One calc.join call for a run of &."""
    if any(_ref_kind(n) == "name" for n in nodes):
        raise _blank_test_error("&")
    parts: list[str] = []
    state.func_stack.append("&")
    try:
        for n in nodes:
            # calc.join raises for a string that spells an error, so quoted text is marked as literal_text.
            part = _wrap_error_spelled_text(_blank_cell(n, state) if _ref_kind(n) == "cell" else _emit_expr(n, state), n)
            # A logical value joined as text is 1 or 0 in Calc: (1>0)&"x" is "1x".
            parts.append(f"({part} * 1.0)" if _yields_logical(n) else part)
    finally:
        state.func_stack.pop()
    parts = _lazy_after_first_computed(parts, nodes)
    return f"calc.join({', '.join(parts)})"


def _is_plain_test(node: Any) -> bool:
    """A comparison for which Calc gives TRUE or FALSE and never an error: each side one cell or a
    number, or one cell against "" with = or <> (an error in a referenced cell stops =PY() before
    Python runs). Python's and/or stop at the first test that decides, which only suits tests like
    these: AND(B1<>0;A1/B1>2) shows the error of its second test in Calc."""
    if not (isinstance(node, OperatorNode) and node.ttype == "operator-infix" and node.tvalue in _COMPARISON_OPS):
        return False
    sides = (node.left, node.right)
    if any(_is_empty_text(side) for side in sides):
        return node.tvalue in ("=", "<>") and any(_ref_kind(side) == "cell" for side in sides)
    return all(_ref_kind(side) == "cell" or _is_number_literal(side) for side in sides)


def _is_number_literal(node: Any) -> bool:
    """15 or 15%."""
    if isinstance(node, OperatorNode) and node.ttype == "operator-postfix":
        node = node.left
    return isinstance(node, OperandNode) and node.tsubtype == "number"


_TRIM_COLON_RE = re.compile(r"(\.?):(\.?)")


def _split_trim_ref(addr: str) -> tuple[str, int]:
    """Split an Excel trim reference into its plain range and calc.trimrange mode.

    Excel writes ``A1:.E10`` for TRIMRANGE(A1:E10, 2, 2) (trailing blanks), ``A1.:E10``
    for (…, 1, 1) (leading) and ``A1.:.E10`` for (…, 3, 3), also on whole columns and
    rows (``A:.A``). Calc stores the unparseable text as an ocBad token
    (sc/source/core/tool/compiler.cxx, ScCompiler::NextNewToken), so getFormulaArray
    hands it to the importer unchanged apart from case. The first colon is always the
    range separator because ':' is not a valid sheet-name character
    (sc/source/core/data/document.cxx, ScDocument::ValidTabName), and Calc syntax never
    puts a sheet separator beside it. A plain reference returns ``(addr, 0)``. A trimmed
    reference whose remaining text is not a cell range or whole-axis range is refused so
    the cell stays native; this runs before canonical() would read the dot as a sheet prefix.
    """
    match = _TRIM_COLON_RE.search(addr)
    if match is None or not (match[1] or match[2]):
        return addr, 0
    plain = f"{addr[:match.start()]}:{addr[match.end():]}"
    _sheet, local = split_sheet_prefix(plain)
    local = local.replace("$", "")
    try:
        valid = ":" in local and (axis_range_bounds(local) is not None or parse_range_string(local) is not None)
    except ValueError:
        valid = False
    if not valid:
        raise TranslationError("UNSUPPORTED_FUNCTION", f"unsupported trim reference {addr}")
    return plain, (1 if match[1] else 0) | (2 if match[2] else 0)


def _range_bounds(addr: str) -> tuple[tuple[int, int], tuple[int, int]]:
    plain, mode = _split_trim_ref(addr)
    if mode:
        raise TranslationError("UNSUPPORTED_FUNCTION", f"trim reference {addr} has no literal bounds")
    _sheet, bare = split_sheet_prefix(plain)
    return parse_range_string(bare.replace("$", ""))


def _emit_dim_count(axis: int, node: FunctionNode, state: _CodegenState) -> str:
    if not node.args:
        raise TranslationError("UNSUPPORTED_ARITY", "ROWS/COLUMNS requires 1 argument")
    arg = node.args[0]
    if isinstance(arg, RangeNode):
        try:
            # A whole column or row is cut to the used cells later, so its size is counted here.
            (sc, sr), (ec, er) = axis_range_bounds(split_sheet_prefix(arg.address)[1]) or _range_bounds(arg.address)
            return str(abs(er - sr) + 1 if axis == 0 else abs(ec - sc) + 1)
        except ValueError:
            pass
    expr = _emit_expr(arg, state)
    return f"np.float64(np.asarray({expr}).shape[{axis}])"


def _emit_row_col(axis: int, node: FunctionNode, state: _CodegenState) -> str:
    if not node.args:
        # An address parse_address cannot read fails as unsupported rather than emit a guessed row/column.
        try:
            col_idx, row_idx = parse_address(state.cell_addr.replace("$", ""))
            return str(row_idx + 1 if axis == 0 else col_idx + 1)
        except ValueError as exc:
            raise TranslationError("UNSUPPORTED_FUNCTION", f"Cannot parse cell address {state.cell_addr}") from exc

    arg = node.args[0]
    if not isinstance(arg, RangeNode):
        raise TranslationError("UNSUPPORTED_FUNCTION", "ROW/COLUMN argument must be a range")

    # _range_bounds strips the sheet prefix and $ so parse_range_string can read =ROW($A$5) or
    # =ROW(Sheet2.A1:A3); anything else raises TranslationError rather than emit a guessed 1.
    try:
        (sc, sr), (ec, er) = _range_bounds(arg.address)
    except ValueError as exc:
        raise TranslationError("UNSUPPORTED_FUNCTION", f"Invalid range in ROW/COLUMN: {arg.address}") from exc

    start, end = (sr, er) if axis == 0 else (sc, ec)
    if start == end:
        return str(start + 1)
    # A column of row numbers or a row of column numbers, shaped like the range, so
    # (A1:A3>0)*ROW(A1:A3) pairs each cell with its own row.
    helper = "row_numbers" if axis == 0 else "column_numbers"
    return f"calc.{helper}({start + 1}, {end + 1})"


def _fold_if(pairs: list[str], default: str, cond_of: Callable[[str], str]) -> str:
    res = default
    for i in range(len(pairs) - 2, -1, -2):
        res = f"({pairs[i + 1]} if {cond_of(pairs[i])} else {res})"
    return res


def _emit_ifs(args: list[str]) -> str:
    if len(args) % 2 != 0:
        raise TranslationError("UNSUPPORTED_ARITY", "IFS arity")
    return _fold_if(args, "calc.na()", lambda cond: cond)


_ROW_COL_EMITTERS = {
    "ROW": (_emit_row_col, 0),
    "COLUMN": (_emit_row_col, 1),
    "ROWS": (_emit_dim_count, 0),
    "COLUMNS": (_emit_dim_count, 1),
}


# getFormulaArray goes through lcl_GetInputString, which uses mapAPItoGrammar(bEnglish, false)
# (sc/source/ui/unoobj/cellsuno.cxx) and spells Analysis add-ins by programmatic name, so
# =EDATE(...) arrives as COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GETEDATE(...). The exact upper-cased
# raw key is tried first, so an add-in whose stripped name is a different GRAM_API built-in
# (DURATION; see the GETDURATION row) keeps its own emitter; the prefix is stripped otherwise.
_ANALYSIS_ADDIN_PREFIX = "COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GET"

# Calc registers these Analysis add-in variants as DOUBLE (scaddins/source/analysis/analysishelper.cxx
# pFuncDatas): they differ from the built-in helpers (e.g. LCM of an all-text range is 0, ISEVEN_ADD
# returns 1/0), so they stay native Calc instead of being stripped onto the built-in emitters.
_NATIVE_DOUBLE_ADDINS = frozenset(
    f"{_ANALYSIS_ADDIN_PREFIX}{name}"
    for name in (
        "ISEVEN",
        "ISODD",
        "GCD",
        "LCM",
        "WEEKNUM",
        "NETWORKDAYS",
        "EFFECT",
        "NOMINAL",
        "CUMIPMT",
        "CUMPRINC",
    )
)


# Functions that take one value per argument. In a normal (non-array) cell Calc gives such an
# argument the cell of a range on the formula's own row (column range) or column (row range):
# implicit intersection, ScInterpreter::DoubleRefToPosSingleRef (interpr4.cxx).
_ONE_VALUE_FUNCTIONS = frozenset({
    "ABS", "ACOS", "ACOSH", "ACOT", "ACOTH", "ASIN", "ASINH", "ATAN", "ATAN2", "ATANH",
    "CEILING", "CEILING.XCL", "CHAR", "CLEAN", "CODE", "COS", "COSH", "COT", "COTH", "CSC", "CSCH",
    "DEGREES", "EVEN", "EXP", "FACT", "FLOOR", "FLOOR.XCL", "INT", "ISO.CEILING", "LEFT", "LEN", "LN", "LOG", "LOG10",
    "LOWER", "MID", "MOD", "ODD", "POWER", "PROPER", "RADIANS", "REPT", "RIGHT", "ROUND",
    "ROUNDDOWN", "ROUNDUP", "SEC", "SECH", "SIGN", "SIN", "SINH", "SQRT", "T", "TAN", "TANH",
    "TRIM", "TRUNC", "UPPER", "VALUE",
    # Every argument of these is one value too: COMBIN(E13:G13;2) in column F reads F13.
    "ARABIC", "BASE", "BIN2DEC", "BIN2HEX", "BIN2OCT", "BITAND", "BITLSHIFT", "BITOR", "BITRSHIFT",
    "BITXOR", "COMBIN", "COMBINA", "DATE", "DATEDIF", "DATEVALUE", "DAY", "DAYS", "DAYS360",
    "DEC2BIN", "DEC2HEX", "DEC2OCT", "DECIMAL", "DELTA", "DOLLAR", "EDATE", "EOMONTH", "EXACT",
    "FACTDOUBLE", "FIND", "FISHER", "FISHERINV", "FIXED", "GAMMA", "GAMMALN", "GESTEP", "HEX2BIN",
    "HEX2DEC", "HEX2OCT", "HOUR", "ISEVEN", "ISODD", "ISOWEEKNUM", "MINUTE", "MONTH", "MROUND",
    "NUMBERVALUE", "OCT2BIN", "OCT2DEC", "OCT2HEX", "PERMUT", "QUOTIENT", "REPLACE", "SEARCH",
    "SECOND", "SUBSTITUTE", "TEXT", "TIME", "TIMEVALUE", "UNICHAR", "UNICODE", "WEEKDAY", "WEEKNUM",
    "YEAR", "YEARFRAC",
})
# One-value functions whose arguments are all numbers. Calc converts TRUE/FALSE, a blank and
# numeric text ("1", "50%") for them (ScInterpreter::GetDouble); NumPy raises on text and keeps
# a bool, so each argument that is not a number literal goes through calc.num.
_NUMERIC_ARG_FUNCTIONS = frozenset({
    "ABS", "ACOS", "ACOSH", "ACOT", "ACOTH", "ASIN", "ASINH", "ATAN", "ATAN2", "ATANH",
    "COS", "COSH", "COT", "COTH", "CSC", "CSCH", "DEGREES", "EVEN", "EXP", "FACT", "INT", "LN",
    "LOG", "LOG10", "MOD", "ODD", "POWER", "RADIANS", "ROUND", "ROUNDDOWN", "ROUNDUP", "SEC",
    "SECH", "SIGN", "SIN", "SINH", "SQRT", "TAN", "TANH", "TRUNC",
})


# Functions whose result is text, which arithmetic reads as a number: --LEFT(A1;2) is common.
_TEXT_RESULT_FUNCTIONS = frozenset({
    "ASC", "BASE", "BIN2HEX", "BIN2OCT", "CHAR", "CLEAN", "CONCAT", "CONCATENATE", "DEC2BIN",
    "DEC2HEX", "DEC2OCT", "DOLLAR", "ENCODEURL", "FIXED", "HEX2BIN", "HEX2OCT", "JIS", "LEFT",
    "LOWER", "MID", "OCT2BIN", "OCT2HEX", "PROPER", "REGEX", "REPLACE", "REPT", "RIGHT",
    "SUBSTITUTE", "T", "TEXT", "TEXTAFTER", "TEXTBEFORE", "TEXTJOIN", "TRIM", "UNICHAR", "UPPER",
})


def _yields_number(node: Any) -> bool:
    """True when the argument is already a number: a number literal, arithmetic, or a numeric function."""
    if isinstance(node, OperandNode):
        return node.tsubtype == "number"
    if isinstance(node, OperatorNode):
        return not _is_logical_node(node) and node.tvalue != "&"
    if isinstance(node, FunctionNode):
        return str(node.tvalue).upper().replace("_XLFN.", "") in _NUMERIC_ARG_FUNCTIONS
    return False


# Lookups whose first argument is one value: outside an array formula Calc intersects a range
# there with the formula's row or column, so VLOOKUP(A1:A9;...) in row 3 looks up A3.
_LOOKUP_VALUE_FUNCTIONS = frozenset({"VLOOKUP", "HLOOKUP", "LOOKUP", "MATCH", "XLOOKUP", "XMATCH"})
# Where each function takes a criterion. Outside an array formula Calc reads a range criterion as
# its cell on the formula's row or column (PopDoubleRefOrSingleRef in ScCountIf and
# IterateParametersIfs, interpr1.cxx), so COUNTIF(G7:K7;E8:G8) in column F uses F8.
_CRITERION_POSITIONS = {
    "COUNTIF": slice(1, 2), "SUMIF": slice(1, 2), "AVERAGEIF": slice(1, 2),
    "COUNTIFS": slice(1, None, 2), "SUMIFS": slice(2, None, 2), "AVERAGEIFS": slice(2, None, 2),
    "MAXIFS": slice(2, None, 2), "MINIFS": slice(2, None, 2),
}
# Functions (and &, =) that pass a one-value result on without forcing array evaluation of their arguments.
_INTERSECTION_CONTEXT = _ONE_VALUE_FUNCTIONS | frozenset({"IF", "IFERROR", "IFNA", "NOT", "&", "="})


def _source_box(arg: Any, state: _CodegenState) -> tuple[str, int, int, int, int] | None:
    """Sheet prefix, first column, first row, last column and last row of a range written in the
    formula or named there; None for anything else (one cell, a whole column, a trimmed range)."""
    kind = _ref_kind(arg)
    if kind == "name":
        address = state.names.get(str(arg.address).upper(), "")
    elif kind == "range":
        address = str(arg.address)
    else:
        return None
    plain, mode = _split_trim_ref(address)
    _sheet, local = split_sheet_prefix(plain)
    if mode or ":" not in local:
        return None
    try:
        (sc, sr), (ec, er) = parse_range_string(local.replace("$", ""))
    except ValueError:
        return None
    return plain[: len(plain) - len(local)], min(sc, ec), min(sr, er), max(sc, ec), max(sr, er)


def _intersect_range_arg(arg: Any, state: _CodegenState, *, as_range: bool = False) -> str | None:
    """Python for the cell of a literal or named range on the formula's row or column, or None to leave it.

    A named column is intersected like its range: VLOOKUP(column1;...) reads the cell of column1 on
    the formula's row. Raises TranslationError when the range has no such cell (Calc shows #VALUE!),
    so the formula stays native.
    """
    box = _source_box(arg, state)
    if box is None:
        return None
    prefix, sc, sr, ec, er = box
    if sc == ec and sr == er:
        return None
    col, row = parse_address(state.cell_addr.replace("$", ""))
    first = split_sheet_prefix(state.names.get(str(arg.address).upper(), "") or str(arg.address))[1].partition(":")[0]
    if sc == ec and sr <= row <= er:
        # The cell follows the formula down, in a column that stays when the range has $ on it.
        cell = f"{'$' if first.startswith('$') else ''}{index_to_column(sc)}{row + 1}"
    elif sr == er and sc <= col <= ec:
        cell = f"{index_to_column(col)}{'$' if '$' in first[1:] else ''}{sr + 1}"
    else:
        raise TranslationError("UNSUPPORTED_FUNCTION", f"range {arg.address} has no cell on the formula's row or column")
    cell = prefix + cell
    # A lookup value is passed as a one-cell range, so an empty cell arrives as None, not 0.
    return state.cell_range_expr(cell) if as_range else state.ref_expr(cell)


def _emit_function(node: FunctionNode, state: _CodegenState) -> str:
    raw_name = str(node.tvalue).upper().replace("_XLFN.", "")
    raw_name = _EXCEL_2010_NAMES.get(raw_name, raw_name)
    if raw_name in _NATIVE_DOUBLE_ADDINS:
        raise TranslationError("UNSUPPORTED_FUNCTION", f"add-in variant {raw_name} differs from built-in helper")
    name = raw_name if raw_name in FUNCTION_EMITTERS else raw_name.removeprefix(_ANALYSIS_ADDIN_PREFIX)
    spec = _ROW_COL_EMITTERS.get(name)
    if spec is not None:
        # ROWS/COLUMNS read a whole array, so a one-value function inside must not intersect.
        state.func_stack.append(name)
        try:
            return spec[0](spec[1], node, state)
        finally:
            state.func_stack.pop()
    emitted = FUNCTION_EMITTERS.get(name)
    if emitted is None:
        raise TranslationError("UNSUPPORTED_FUNCTION", f"unsupported function {name}")
    first = node.args[0] if node.args else None
    if name in _SINGLE_CELL_BLANK_TESTS and _ref_kind(first) == "name":
        raise _blank_test_error(name)
    if name in ("ISTEXT", "ISNONTEXT", "ISLOGICAL") and _ref_kind(first) == "cell":
        # A ="" cell is text to Calc but arrives as None like an empty cell, and a TRUE() cell
        # arrives as the number 1, so ISTEXT, ISNONTEXT and ISLOGICAL of one cell keep the native formula.
        raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} of a single cell stays native")
    if name == "ISBLANK" and isinstance(first, RangeNode) and _ref_kind(first) == "cell" and len(node.args or []) == 1:
        if node is state.root:
            # =ISBLANK(A1) alone would only pass Calc's own answer through Python.
            raise TranslationError("UNSUPPORTED_FUNCTION", "ISBLANK of a single cell alone stays native")
        # Calc's own ISBLANK of the cell is passed in, so the cell itself is not read.
        return f"calc.blank_flag({state.blank_flag(first.address)})"
    if name in ("LINEST", "LOGEST") and len(node.args or []) > 3 and not _is_false_literal((node.args or [])[3]):
        # The statistics rows (standard errors, r2, F, ...) are not ported, so a formula that asks
        # for them keeps the native formula: INDEX(LOGEST(...;TRUE();TRUE());2;1) is a standard error.
        raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} statistics stay native")
    if name == "AGGREGATE" and [str(a.tvalue) for a in (node.args or [])[1:2]] not in (["4"], ["6"]):
        # Options 4 and 6 skip nothing or errors. Every other option leaves out hidden rows or cells
        # that hold a SUBTOTAL or AGGREGATE of their own, which =PY() cannot see in the values.
        raise TranslationError("UNSUPPORTED_FUNCTION", "AGGREGATE that skips hidden rows or nested totals stays native")
    if name == "INDEX" and all(f in _INTERSECTION_CONTEXT for f in state.func_stack) and _index_picks_a_line(list(node.args or []), state):
        # A formula that wants one value reads the cell of that row or column on its own line, which
        # moves with the formula and not with the range. =PY() cannot know where it is.
        raise TranslationError("UNSUPPORTED_FUNCTION", "INDEX of a whole row or column stays native where one value is needed")
    if _error_input_ref(name, list(node.args or [])):
        raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} of a reference stays native (an error there stops =PY() before {name} runs)")
    intersect = name in _ONE_VALUE_FUNCTIONS and all(f in _INTERSECTION_CONTEXT for f in state.func_stack)
    text_positions = _text_arg_positions(name, node)
    arg_nodes = list(node.args or [])
    if name in _SUM_LIKE | _A_FUNCTIONS and any(_is_text_operand(arg) for arg in arg_nodes):
        # Calc converts a direct text argument by the document's conversion setting.
        raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} of a text argument stays native")
    if name in _COUNT_FUNCTIONS and any(_computes_from_range(arg) for arg in arg_nodes):
        # Outside an array formula Calc intersects A1:A6>0 with the formula's row first, so
        # COUNT(A1:A6>0) counts one value or none, not six.
        raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} of a computed range stays native")
    if name in _SUM_LIKE and any(_sum_arg_kind(arg) == "mixed" for arg in arg_nodes):
        raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} of an IF that mixes a reference and a computed value stays native")
    for i in text_positions:
        arg = arg_nodes[i]
        if (name in _JOIN_FUNCTIONS or name == "SWITCH") and _ref_kind(arg) == "name":
            raise _blank_test_error(name)
        if name == "CONCATENATE" and _ref_kind(arg) == "range":
            raise TranslationError("UNSUPPORTED_FUNCTION", "CONCATENATE of a range stays native")
    one_value_context = all(f in _INTERSECTION_CONTEXT for f in state.func_stack)
    lookup_value = name in _LOOKUP_VALUE_FUNCTIONS and one_value_context
    state.func_stack.append(name)
    try:
        criteria = set(range(len(arg_nodes))[_CRITERION_POSITIONS[name]]) if name in _CRITERION_POSITIONS and one_value_context else set()
        crossed = [
            _intersect_range_arg(arg, state, as_range=lookup_value and i == 0)
            if intersect or (lookup_value and i == 0) or i in criteria
            else None
            for i, arg in enumerate(node.args or [])
        ]
        # An empty cell is "" in a text argument, not "0" (LEN(A1) is 0), and ISNUMBER of an empty
        # cell is FALSE: such a cell is passed as A1:A1.
        blank_cells = {i for i in text_positions if _ref_kind(arg_nodes[i]) == "cell"}
        if name in _SINGLE_CELL_BLANK_TESTS and _ref_kind(first) == "cell":
            blank_cells.add(0)
        if name in _SUMX_NUMBERS_ONLY:
            # An empty single cell arrives as 0, and SUMX2MY2 and SUMX2PY2 would count that pair,
            # which Calc drops: SUMX2PY2(A1;B1) is 0 when A1 is empty and B1 is 3.
            for arg in arg_nodes:
                _check_sumx_single_cells(arg, "SUMX2MY2 or SUMX2PY2")
            blank_cells.update(i for i, arg in enumerate(arg_nodes) if _ref_kind(arg) == "cell")
        if name in _NUMBERS_FUNCTIONS:
            # AVERAGE(A1;B1) skips an empty cell; passed as A1 it would arrive as 0 and count.
            blank_cells.update(i for i, arg in enumerate(arg_nodes) if _ref_kind(arg) == "cell")
        if name in _LOOKUP_VALUE_FUNCTIONS and _ref_kind(first) == "cell":
            # An empty lookup cell finds nothing in Calc (#N/A); passed as A1 it would be 0 and find 0.
            blank_cells.add(0)
        if name in _CELL_AS_RANGE:
            for arg in arg_nodes:
                _check_sumx_single_cells(arg, name)
            blank_cells.update(i for i, arg in enumerate(arg_nodes) if _ref_kind(arg) == "cell")
        if name == "NPV":
            # NPV skips an empty cell without counting a period, so its value cells are passed as ranges.
            for arg in arg_nodes[1:]:
                _check_sumx_single_cells(arg, name)
            blank_cells.update(i for i, arg in enumerate(arg_nodes) if i > 0 and _ref_kind(arg) == "cell")
        args = [
            c or (_blank_cell(arg, state) if i in blank_cells else _emit_expr(arg, state))
            for i, (c, arg) in enumerate(zip(crossed, node.args or []))
        ]
        if name in _NUMERIC_ARG_FUNCTIONS:
            args = [
                a if _yields_number(arg) else f"calc.num({a}{', 1' if c or _ref_kind(arg) in ('cell', 'name') else ''})"
                for a, c, arg in zip(args, crossed, node.args or [])
            ]
    finally:
        state.func_stack.pop()
    if name in _CONDITION_ARGS:
        # A cell as a condition is read with Calc's rules: the text FALSE is false, not a
        # non-empty Python string. A calc.* comparison can return an error token, which
        # Python would treat as true.
        for i in range(len(arg_nodes))[_CONDITION_ARGS[name]]:
            if _ref_kind(arg_nodes[i]) == "cell":
                args[i] = f"calc.as_bool({args[i]})"
            elif _is_computed_comparison(arg_nodes[i]) and args[i].startswith("calc."):
                args[i] = f"calc.logical({args[i]})"
    if name in _BRANCH_ARGS and _needs_literal_text(state):
        # A branch's quoted "#N/A" is text, so SUM(IF(A1>0;"#N/A";0)) is #VALUE! and LEN(IF(A1>0;"#N/A";"ok")) is 4.
        for i in range(len(arg_nodes))[_BRANCH_ARGS[name]]:
            if i not in text_positions and _is_error_spelled_text(arg_nodes[i]):
                args[i] = f"calc.literal_text({args[i]})"
    if name in _SUM_LIKE:
        args = [_sum_argument(code, arg, len(arg_nodes) > 1) for code, arg in zip(args, arg_nodes)]
    if name in _COUNT_FUNCTIONS:
        args = [f"lambda: {a}" if isinstance(n, (FunctionNode, OperatorNode)) and not _is_logical_literal(n) else a for a, n in zip(args, arg_nodes)]
    if name in _SUMX_FUNCTIONS:
        # A single cell arrives as its value, so one holding the text "#REF!" would be that error:
        # pass a reference as a range. INDEX wraps itself, only when its source is a reference.
        args = [f"calc.ref_cells({a})" if _ref_kind(n) is not None else a for a, n in zip(args, arg_nodes)]
    if name == "TYPE" and _is_error_spelled_text(first):
        # A quoted "#N/A" is text: TYPE("#N/A") is 2, not 16.
        args[0] = f"calc.literal_text({args[0]})"
    if name == "VDB":
        # A quoted "#N/A" is text, so VDB(1000;0;5;0;1;2;"#N/A") is #VALUE!, not #N/A.
        args = [f"calc.literal_text({a})" if _is_error_spelled_text(n) else a for a, n in zip(args, arg_nodes)]
    for i in text_positions:
        if _is_error_spelled_text(arg_nodes[i]):
            # A quoted "#N/A" is text, not an error: CONCAT("#N/A";"x") is "#N/Ax".
            args[i] = f"calc.literal_text({args[i]})"
        if _yields_logical(arg_nodes[i]):
            # A logical value in a text argument is the number 1 or 0: LEFT(TRUE();2) is "1".
            args[i] = f"({args[i]} * 1.0)"
    if name in _LAZY_ARGS:
        # Calc evaluates only the argument it returns: IFERROR(5;1/0) is 5 and CHOOSE(1;2;1/0) is 2.
        # A computed argument is passed as a function so Python skips it too.
        for i in range(len(arg_nodes))[_LAZY_ARGS[name]]:
            args[i] = _lazy_arg(args[i], arg_nodes[i])
    if name in ("AND", "OR") and arg_nodes and all(_is_plain_test(arg) for arg in arg_nodes):
        # Calc gives TRUE or FALSE for each test and never an error, so a skipped test could not change Calc's answer.
        word = f" {name.lower()} "
        return f"({word.join(args)})"
    if name == "IF" and len(args) == 3 and args[0] == f"calc.iserror_raised(lambda: calc.iserror({args[2]}), 'iserror')":
        # IF(ISERROR(x);y;x) is IFERROR(x;y), which computes x once.
        return FUNCTION_EMITTERS["IFERROR"]([args[2], _lazy_arg(args[1], arg_nodes[1])])
    code = emitted(args)
    if name == "INDEX" and _index_gives_sumx_reference(node, state):
        # INDEX returns a plain list, so a reference it gives loses its cell types: pass it as a range.
        code = f"calc.ref_cells({code})"
    if name in _CELLWISE_IS and node is not state.root and _may_be_range(first):
        # Inside SUMPRODUCT or arithmetic, ISNUMBER(A1:A5) is one result per cell.
        return f"calc.cellwise(calc.{name.lower()}, {args[0]})"
    if name in _RAISED_ERROR_TESTS:
        if _is_error_spelled_text(first):
            # A quoted "#N/A" is text: ISERROR("#N/A") and ISNA("#N/A") are FALSE.
            code = emitted([f"calc.literal_text({args[0]})"])
        # Python raises for 1/0 and other errors the formula computes, before the helper sees a
        # value; in Calc ISERROR(1/0) is TRUE and ISNA(1/0) is FALSE.
        return f"calc.iserror_raised(lambda: {code}, '{name.lower()}')"
    if name in _ERROR_VALUED_LOGICAL and node is not state.root:
        # The helper returns its error as a value; inside IF, NOT or arithmetic a token would read as true.
        return f"calc.logical({code})"
    return code


def _lazy_arg(code: str, node: Any) -> str:
    """A computed argument as a function, so Python evaluates it only when Calc would."""
    return f"lambda: {code}" if isinstance(node, (FunctionNode, OperatorNode)) else code


def _lazy_after_first_computed(parts: list[str], nodes: list[Any]) -> list[str]:
    """Defer every computed part after the first one so the leftmost error wins."""
    seen = False
    out: list[str] = []
    for part, node in zip(parts, nodes):
        out.append(_lazy_arg(part, node) if seen else part)
        if isinstance(node, (FunctionNode, OperatorNode)):
            seen = True
    return out


def _text_arg_positions(name: str, node: FunctionNode) -> list[int]:
    if name == "SWITCH":
        arg_nodes = list(node.args or [])
        if not arg_nodes or _yields_logical(arg_nodes[0]):
            return []
        # Switched value (0) and every case position: cells are passed as A1:A1 so an empty cell is
        # not read as 0 (on stock Calc an error in that cell then shows Err:504 instead of its own
        # error, see docs/calc/py-data-shapes.md), quoted error text becomes literal_text, and
        # logical cases like TRUE() become 1.0/0.0 as in Calc.
        case_end = 1 + 2 * ((len(arg_nodes) - 1) // 2)
        return [0, *range(1, case_end, 2)]
    if name not in _TEXT_ARGS:
        return []
    count = len(node.args or [])
    positions = _TEXT_ARGS[name]
    return list(range(count)) if positions is None else [i for i in positions if i < count]


# Functions that return a reference: SUM skips the text of the cell they point at.
_REFERENCE_FUNCTIONS = frozenset({"INDEX", "OFFSET", "INDIRECT", "XLOOKUP"})
# Arguments that Calc evaluates only when needed: the fallback of IFERROR and IFNA, the options of
# CHOOSE, and the cases and results of SWITCH. IF and IFS become Python conditionals, which are lazy already.
_LAZY_ARGS: dict[str, slice] = {"IFERROR": slice(1, 2), "IFNA": slice(1, 2), "CHOOSE": slice(1, None), "SWITCH": slice(1, None)}
# Functions that return one of their arguments, by position.
_BRANCH_ARGS: dict[str, slice] = {
    "IF": slice(1, 3), "IFERROR": slice(0, 2), "IFNA": slice(0, 2), "CHOOSE": slice(1, None),
    "IFS": slice(1, None, 2), "SWITCH": slice(1, None),
}


def _is_text_operand(node: Any) -> bool:
    return isinstance(node, OperandNode) and node.tsubtype == "text"


def _sum_arg_kind(node: Any) -> str:
    """"reference" when the argument is a reference in Calc (a cell, range or name, INDEX/OFFSET/
    INDIRECT/XLOOKUP, or IF/CHOOSE/IFERROR whose branches are references or numbers), "value"
    when no branch is a reference, and "mixed" when it depends on the branch taken:
    SUM(IF(A1>0;"x";B1)) is #VALUE! when the text is chosen and skips B1's text otherwise."""
    if _ref_kind(node) is not None:
        return "reference"
    if isinstance(node, FunctionNode):
        name = str(node.tvalue).upper().replace("_XLFN.", "")
        if name in _REFERENCE_FUNCTIONS:
            return "reference"
        if name in _BRANCH_ARGS:
            # A number counts the same whether SUM takes it as a reference or a value.
            kinds = {_sum_arg_kind(b) for b in list(node.args or [])[_BRANCH_ARGS[name]] if b is not None and not _yields_number(b)}
            if kinds == {"reference"}:
                return "reference"
            if "reference" in kinds or "mixed" in kinds:
                return "mixed"
    return "value"


# Arguments that each function tests for truth.
_CONDITION_ARGS = {"IF": slice(0, 1), "NOT": slice(0, 1), "IFS": slice(0, None, 2)}


_LITERAL_TEXT_CONTEXT = frozenset({"SUM", "PRODUCT", "VDB", "TYPE", "SWITCH", "&", "="}) | _RAISED_ERROR_TESTS | frozenset(_TEXT_ARGS)


def _needs_literal_text(state: _CodegenState) -> bool:
    """True when a branch's quoted error-spelled text ("#N/A", "err:502") would be misread as an
    error by an enclosing SUM/PRODUCT/VDB/TYPE, error test, text function, & operator, or comparison.
    ISNA(IF(...;"#N/A";...)), LEN(IF(...;"#N/A";"ok")), and IF(...;"#N/A";"ok")=... all see text,
    not an error."""
    for outer in reversed(state.func_stack):
        if outer in _LITERAL_TEXT_CONTEXT:
            return True
        if outer not in _BRANCH_ARGS:
            return False
    return False


# Functions that pass a reference operand on to the function around them.
_REFERENCE_PASSTHROUGH = frozenset(_BRANCH_ARGS) | {"INDEX"}


def _returns_reference(node: Any) -> bool:
    """True when node is a reference in Calc and every branch it can take is one: a cell, range or
    name, INDEX of such a source, or IF/CHOOSE/IFERROR whose branches are. INDEX of a computed
    array, such as INDEX(A1:A2>0;0;1), returns computed values, not a reference."""
    if _ref_kind(node) is not None:
        return True
    if not isinstance(node, FunctionNode):
        return False
    name = str(node.tvalue).upper().replace("_XLFN.", "")
    args = list(node.args or [])
    if name == "INDEX":
        return bool(args) and _returns_reference(args[0])
    if name in _BRANCH_ARGS:
        branches = [b for b in args[_BRANCH_ARGS[name]] if b is not None]
        return bool(branches) and all(_returns_reference(b) for b in branches)
    return False


def _is_false_literal(node: Any) -> bool:
    """FALSE(), FALSE, 0 or a left-out argument."""
    if node is None:
        return True
    if isinstance(node, OperandNode):
        text = str(node.tvalue).upper()
        return text == "FALSE" or (node.tsubtype == "number" and float(text) == 0)
    return isinstance(node, FunctionNode) and str(node.tvalue).upper() == "FALSE" and not node.args


def _index_picks_a_line(args: list[Any], state: _CodegenState) -> bool:
    """True for an INDEX written to give a whole row or column of a range: INDEX(A1:C3;0;2), INDEX(A1:C3;2)."""
    box = _source_box(args[0], state)
    if box is None:
        return False
    _sheet, sc, sr, ec, er = box
    if len(args) == 2:
        return (sc != ec and sr != er) or (_is_false_literal(args[1]) and (sc != ec or sr != er))
    # The row 0 of a one-row range is that row's one cell.
    return (sr != er and _is_false_literal(args[1])) or (sc != ec and _is_false_literal(args[2]))


def _index_gives_sumx_reference(node: FunctionNode, state: _CodegenState) -> bool:
    """True when this INDEX returns a sheet reference that a SUMX2MY2, SUMX2PY2 or SUMXMY2 operand
    uses, directly or through IF/CHOOSE/IFERROR branches or another INDEX."""
    args = list(node.args or [])
    if not args or not _returns_reference(args[0]):
        return False
    for outer in reversed(state.func_stack):
        if outer in _SUMX_FUNCTIONS:
            return True
        if outer not in _REFERENCE_PASSTHROUGH:
            return False
    return False


def _sum_argument(code: str, node: Any, several: bool) -> str:
    """One SUM argument with Calc's rules (IterateParameters, interpr6.cxx).

    A reference passes as it is, so SUM skips the text and logical text of its cells. A computed
    value goes through calc.sum_scalar: TRUE counts 1 and text is #VALUE!, as in
    SUM(IF(A1>0;TRUE();2)) and SUM(VLOOKUP(...)) of a text cell. With several arguments, a
    computed argument is passed as a function, so an error it raises (1/0, LEFT("x";"bad"))
    becomes its value and the leftmost error still wins.
    """
    computed = isinstance(node, (FunctionNode, OperatorNode))
    if _sum_arg_kind(node) == "reference":
        return f"calc.sum_scalar(lambda: {code}, reference=True)" if several and computed else code
    lazy = several and computed
    if _yields_logical(node) and not lazy:
        return f"({code} * 1.0)"
    if _yields_number(node) and not lazy:
        return code
    return f"calc.sum_scalar(lambda: {code})" if lazy else f"calc.sum_scalar({code})"


def _is_logical_literal(node: Any) -> bool:
    if isinstance(node, FunctionNode):
        return str(node.tvalue).upper() in ("TRUE", "FALSE") and not node.args
    return isinstance(node, OperandNode) and node.tsubtype != "text" and str(node.tvalue).upper() in ("TRUE", "FALSE")


def _yields_logical(node: Any) -> bool:
    """True when the emitted code gives a Python or NumPy bool: TRUE(), a comparison, AND, or an
    IF whose value branches are all logical (an omitted third branch is FALSE)."""
    if _is_logical_node(node) or _is_logical_literal(node):
        return True
    if isinstance(node, FunctionNode) and str(node.tvalue).upper() == "IF":
        branches = list(node.args or [])[1:3]
        return bool(branches) and all(b is not None and _yields_logical(b) for b in branches)
    return False


def _emit_aggregate(args: list[str]) -> str:
    try:
        fn = int(args[0])
    except ValueError as exc:
        raise TranslationError("UNSUPPORTED_FUNCTION", "AGGREGATE requires a numeric literal in 1..13 as first argument") from exc
    if not (1 <= fn <= 13):
        raise TranslationError("UNSUPPORTED_FUNCTION", f"AGGREGATE function_num {fn} not supported")
    return f"calc.aggregate({', '.join(args)})"


_MATCH_MODES = {"1": "-1", "0": "0", "(-1)": "1"}


def _emit_match(args: list[str]) -> str:
    # Calc MATCH (sc/source/core/tool/interpr1.cxx:ScInterpreter::ScMatch) defaults
    # match_type to 1 (largest <=), 0 is exact, -1 is smallest >=, and a miss is #N/A.
    # A non-literal type stays native Calc.
    mode = "-1" if len(args) == 2 else _MATCH_MODES.get(args[2])
    if mode is None:
        raise TranslationError("UNSUPPORTED_FUNCTION", "MATCH type must be a literal 1, 0 or -1")
    return f"calc.match({args[0]}, {args[1]}, {mode})"


def _arity(name: str, lo: int, hi: int | None, build: Callable[[list[str]], str]) -> Callable[[list[str]], str]:
    def emitter(args: list[str]) -> str:
        if len(args) < lo or (hi is not None and len(args) > hi):
            expected: int | str = lo if hi == lo else (f">={lo}" if hi is None else f"{lo}-{hi}")
            raise TranslationError("UNSUPPORTED_ARITY", f"{name} expects {expected} args, got {len(args)}")
        return build(args)

    return emitter


def _exact(name: str, n: int, template: str) -> Callable[[list[str]], str]:
    return _arity(name, n, n, lambda args: template.format(*args))


def _calc(name: str, min_args: int = 1, max_args: int | None = None) -> Callable[[list[str]], str]:
    return _arity(name, min_args, max_args, lambda args: f"calc.{name}({', '.join(args)})")


def _emit_duration(args: list[str]) -> str:
    # GRAM_API spells SC_OPCODE_PDURATION as DURATION (3 args), while Excel-style input
    # and other callers may pass the 5-6 arg bond DURATION under the bare name.
    if len(args) == 3:
        return f"calc.pduration({', '.join(args)})"
    if 5 <= len(args) <= 6:
        return f"calc.duration({', '.join(args)})"
    raise TranslationError("UNSUPPORTED_ARITY", f"DURATION expects 3 or 5-6 args, got {len(args)}")


def _emit_text(args: list[str]) -> str:
    value, code = args
    try:
        literal = ast.literal_eval(code)
    except (SyntaxError, ValueError):
        literal = None  # a cell or an expression
    if isinstance(literal, str):
        try:
            format_value(0.0, literal, EN_US, 0)
        except UnsupportedFormat as exc:
            raise TranslationError("UNSUPPORTED_FUNCTION", f"TEXT format {code} needs Calc's own formatter ({exc})") from exc
    return f"calc.fmt({value}, {code})"


# Aggregates that read their arguments through calc.numbers, which skips blanks and text.
_NUMBERS_FUNCTIONS = frozenset({"AVERAGE", "MAX", "MIN", "STDEV", "STDEVP", "VAR", "VARP", "MEDIAN"})


def _numbers_agg(name: str, call: str, extra: str = "") -> Callable[[list[str]], str]:
    # Calc skips text cells and blanks and counts booleans (AVERAGE: IterateParameters, interpr6.cxx;
    # MEDIAN: GetNumberSequenceArray, interpr3.cxx; STDEV/VAR: GetStVarParams, interpr1.cxx).
    # Literal string args are #VALUE! in Calc, so they stay native; empty or one-number input: see
    # calc.numbers docstring.
    def build(args: list[str]) -> str:
        if any(arg.startswith(('"', "'")) for arg in args):
            raise TranslationError("UNSUPPORTED_FUNCTION", f"{name} string-literal argument stays native")
        return f"{call}(calc.numbers({', '.join(args)}){extra})"

    return _arity(name, 1, None, build)


# Excel 2010 names that are the older function under a new name, with the same arguments.
_EXCEL_2010_NAMES = {
    "BINOM.DIST": "BINOMDIST",
    "COVARIANCE.P": "COVAR",
    "EXPON.DIST": "EXPONDIST",
    "GAMMA.DIST": "GAMMADIST",
    "GAMMA.INV": "GAMMAINV",
    "LOGNORM.INV": "LOGINV",
    "NORM.DIST": "NORMDIST",
    "PERCENTILE.INC": "PERCENTILE",
    "POISSON.DIST": "POISSON",
    "STDEV.P": "STDEVP",
    "STDEV.S": "STDEV",
    "T.TEST": "TTEST",
    "VAR.P": "VARP",
    "VAR.S": "VAR",
    "WEIBULL.DIST": "WEIBULL",
}

# Calc function name -> emitter. Each emitter takes the arguments already spelled as Python
# (data, data[i], literals) and returns one expression; a wrong argument count raises
# TranslationError("UNSUPPORTED_ARITY"). Every calc.NAME( an emitter writes must be in
# HELPER_NAMES; test_calc_helper_name_and_arity_contracts probes each row to check that.
# Any other name an emitter writes must exist in the =PY() sandbox, checked by
# test_emitted_formulas_use_only_sandbox_names.
FUNCTION_EMITTERS: dict[str, Callable[[list[str]], str]] = {
    "ACCRINT": _calc("accrint", 6, 8),
    "ACCRINTM": _calc("accrintm", 3, 5),
    "AMORDEGRC": _calc("amordegrc", 6, 7),
    "AMORLINC": _calc("amorlinc", 6, 7),
    "COUPDAYBS": _calc("coupdaybs", 3, 4),
    "COUPDAYS": _calc("coupdays", 3, 4),
    "COUPDAYSNC": _calc("coupdaysnc", 3, 4),
    "COUPNCD": _calc("coupncd", 3, 4),
    "COUPNUM": _calc("coupnum", 3, 4),
    "COUPPCD": _calc("couppcd", 3, 4),
    "CUMIPMT": _calc("cumipmt", 6, 6),
    "CUMPRINC": _calc("cumprinc", 6, 6),
    "DB": _calc("db", 4, 5),
    "DDB": _calc("ddb", 4, 5),
    "DISC": _calc("disc", 4, 5),
    "SUM": _calc("sum_", 1),
    "AVERAGE": _numbers_agg("AVERAGE", "np.mean"),
    "PRODUCT": _calc("product", 1),
    "MAX": _numbers_agg("MAX", "calc.max_or_zero"),
    "MIN": _numbers_agg("MIN", "calc.min_or_zero"),
    "COUNT": _calc("count", 1),
    "COUNTA": _calc("counta", 1),
    "ABS": _exact("ABS", 1, "np.abs({0})"),
    "SQRT": _exact("SQRT", 1, "np.sqrt({0})"),
    "SIGN": _exact("SIGN", 1, "np.sign({0})"),
    "INT": _calc("floor", 1, 1),
    # TRUNC is ROUNDDOWN (ScRoundDown, interpr2.cxx, rounds toward zero on the 15-digit value).
    "TRUNC": _calc("rounddown", 1, 2),
    "EXP": _exact("EXP", 1, "np.exp({0})"),
    "LN": _exact("LN", 1, "np.log({0})"),
    "LOG10": _exact("LOG10", 1, "np.log10({0})"),
    # Parenthesize every compound or infix emitter (MOD, POWER, QUOTIENT,
    # and the rest). Without the outer parentheses, =2*MOD(A1;B1) emits
    # (2 * a % b), which Python evaluates as (2*a)%b, and 1/LOG(...)
    # becomes (1/np.log(a)/np.log(b)).
    "MOD": _exact("MOD", 2, "({0} % {1})"),
    # power_cells keeps a #VALUE! operand: IEEE pow gives 1 for NaN ** 0 and 1 ** NaN.
    "POWER": _exact("POWER", 2, "calc.power_cells({0}, {1})"),
    "ROUND": _calc("round_", 1, 2),
    "SIN": _exact("SIN", 1, "np.sin({0})"),
    "COS": _exact("COS", 1, "np.cos({0})"),
    "TAN": _exact("TAN", 1, "np.tan({0})"),
    "NOT": _exact("NOT", 1, "(not {0})"),
    "TRUE": lambda _a: "True",
    "FALSE": lambda _a: "False",
    "PI": lambda _a: "math.pi",
    # Omitted IF else-branch is FALSE in Excel and Calc; arity must allow two-arg IF(cond; val).
    "IF": _arity("IF", 2, 3, lambda a: f"({a[1]} if {a[0]} else False)" if len(a) == 2 else f"({a[1]} if {a[0]} else {a[2]})"),
    "IFS": _arity("IFS", 2, None, _emit_ifs),
    "SWITCH": _calc("switch", 3),
    "AND": _calc("and_", 1, None),
    "OR": _calc("or_", 1, None),
    # Text
    "CONCATENATE": _calc("join", 0),
    "CONCAT": _calc("concat", 1),
    "LEFT": _calc("left", 1, 2),
    "RIGHT": _calc("right", 1, 2),
    "MID": _calc("mid", 3, 3),
    "LEN": _exact("LEN", 1, "np.float64(len(calc.py_str({0})))"),
    "LOWER": _exact("LOWER", 1, "calc.py_str({0}).lower()"),
    "UPPER": _exact("UPPER", 1, "calc.py_str({0}).upper()"),
    "PROPER": _exact("PROPER", 1, "calc.py_str({0}).title()"),
    "TRIM": _calc("trim", 1, 1),
    "SUBSTITUTE": _calc("substitute", 3, 4),
    "REPLACE": _calc("replace", 4, 4),
    "FIND": _calc("find", 2, 3),
    "SEARCH": _calc("search", 2, 3),
    "VALUE": _calc("value", 1, 1),
    # Date & Time — use auto-imported ``dt`` (datetime as dt)
    "TODAY": lambda _a: "np.float64(calc.toserial(dt.date.today()))",
    "NOW": lambda _a: "np.float64(calc.toserial(dt.datetime.now()))",
    "YEAR": _calc("year", 1, 1),
    "MONTH": _calc("month", 1, 1),
    "DAY": _calc("day", 1, 1),
    # Statistical
    "STDEV": _numbers_agg("STDEV", "np.std", ", ddof=1"),
    "STDEVP": _numbers_agg("STDEVP", "np.std", ", ddof=0"),
    "VAR": _numbers_agg("VAR", "np.var", ", ddof=1"),
    "VARP": _numbers_agg("VARP", "np.var", ", ddof=0"),
    "TRANSPOSE": _exact("TRANSPOSE", 1, "np.asarray({0}).T.tolist()"),
    # Lookup & Reference
    "VLOOKUP": _calc("vlookup", 3, 4),
    "HLOOKUP": _calc("hlookup", 3, 4),
    "INDEX": _calc("index", 2, 3),
    "MATCH": _arity("MATCH", 2, 3, _emit_match),
    # Logical
    "IFERROR": _exact("IFERROR", 2, "calc.iferror(lambda: {0}, {1})"),
    "IFNA": _exact("IFNA", 2, "calc.ifna(lambda: {0}, {1})"),
    # Math & Trig
    "ASIN": _exact("ASIN", 1, "np.arcsin({0})"),
    "ACOS": _exact("ACOS", 1, "np.arccos({0})"),
    "ATAN": _exact("ATAN", 1, "np.arctan({0})"),
    "ATAN2": _exact("ATAN2", 2, "np.arctan2({1}, {0})"),
    "ACOSH": _exact("ACOSH", 1, "np.arccosh({0})"),
    "ASINH": _exact("ASINH", 1, "np.arcsinh({0})"),
    "ATANH": _exact("ATANH", 1, "np.arctanh({0})"),
    "COSH": _exact("COSH", 1, "np.cosh({0})"),
    "SINH": _exact("SINH", 1, "np.sinh({0})"),
    "TANH": _exact("TANH", 1, "np.tanh({0})"),
    "DEGREES": _exact("DEGREES", 1, "np.degrees({0})"),
    "RADIANS": _exact("RADIANS", 1, "np.radians({0})"),
    "GCD": _calc("gcd", 1),
    "LCM": _calc("lcm", 1),
    "FACT": _calc("fact", 1, 1),
    "COMBIN": _calc("combin", 2, 2),
    "REPT": _calc("rept", 2, 2),
    "EXACT": _exact("EXACT", 2, "(calc.py_str({0}) == calc.py_str({1}))"),
    "ARABIC": _calc("arabic", 1, 1),
    "CLEAN": _calc("clean", 1, 1),
    "DOLLAR": _calc("dollar", 1, 2),
    "ENCODEURL": _calc("encodeurl", 1, 1),
    "FIXED": _calc("fixed", 1, 3),
    "JIS": _calc("jis", 1, 1),
    "NUMBERVALUE": _calc("numbervalue", 1, 3),
    "T": _calc("t", 1, 1),
    "TEXTAFTER": _calc("textafter", 2, 6),
    "TEXTBEFORE": _calc("textbefore", 2, 6),
    "TEXTSPLIT": _calc("textsplit", 2, 6),
    "UNICHAR": _calc("unichar", 1, 1),
    "UNICODE": _calc("unicode", 1, 1),
    "BESSELI": _calc("besseli", 2, 2),
    "BESSELJ": _calc("besselj", 2, 2),
    # Date & Time
    "DATE": _calc("date", 3, 3),
    "HOUR": _calc("hour", 1, 1),
    "MINUTE": _calc("minute", 1, 1),
    "SECOND": _calc("second", 1, 1),
    "DATEVALUE": _calc("datevalue", 1, 1),
    "TIMEVALUE": _calc("timevalue", 1, 1),
    # Conditional Aggregates
    "SUMIF": _calc("sumif", 2, 3),
    "SUMIFS": _calc("sumifs", 3),
    "COUNTIF": _calc("countif", 2, 2),
    "COUNTIFS": _calc("countifs", 2),
    "AVERAGEIF": _calc("averageif", 2, 3),
    "AVERAGEIFS": _calc("averageifs", 3),
    "MAXIFS": _calc("maxifs", 3),
    "MINIFS": _calc("minifs", 3),
    "N": _calc("n", 1, 1),
    "TYPE": _calc("type", 1, 1),
    # Lookup & Reference (XLOOKUP)
    "XLOOKUP": _calc("xlookup", 3, 6),
    # Text (TEXTJOIN, REGEX)
    "TEXTJOIN": _calc("textjoin", 3),
    "REGEX": _calc("regex", 2, 4),
    # Date & Time (EOMONTH, NETWORKDAYS)
    "EOMONTH": _calc("eomonth", 2, 2),
    "NETWORKDAYS": _calc("networkdays", 2, 3),
    # Information, rounding and other common functions
    # SUBTOTAL has no emitter: it leaves out filtered rows and cells that hold a SUBTOTAL of their
    # own, so a grand total does not count its subtotals twice (ScSubTotal, interpr1.cxx), and
    # =PY() is passed only the values.
    "ISBLANK": _calc("isblank", 1, 1),
    "ISNUMBER": _calc("isnumber", 1, 1),
    "ISNA": _calc("isna", 1, 1),
    "ISERROR": _calc("iserror", 1, 1),
    "LOOKUP": _calc("lookup", 2, 3),
    "MEDIAN": _numbers_agg("MEDIAN", "np.median"),
    # Without dtype='object', a CalcRange of numbers and blanks (or one blank) becomes float64 with NaN blanks.
    "COUNTBLANK": _exact("COUNTBLANK", 1, "sum(1 for x in np.asarray({0}, dtype='object').ravel() if x is None or x == '')"),
    "ROUNDUP": _calc("roundup", 1, 2),
    "ROUNDDOWN": _calc("rounddown", 1, 2),
    "ROUNDSIG": _calc("roundsig", 2, 2),
    # ODF CEILING/FLOOR (ScCeil/ScFloor): a negative number rounds toward zero, opposite signs are Err:502.
    "CEILING": _calc("ceiling", 1, 3),
    "FLOOR": _calc("floor", 1, 3),
    # The Excel CEILING and FLOOR an .xlsx opens with (ScCeil_MS/ScFloor_MS), and ISO.CEILING.
    "CEILING.XCL": _calc("ceiling_xcl", 2, 2),
    "FLOOR.XCL": _calc("floor_xcl", 2, 2),
    "ISO.CEILING": _calc("iso_ceiling", 1, 2),
    "VDB": _calc("vdb", 5, 7),
    "SUMX2MY2": _calc("sumx2my2", 2, 2),
    "SUMX2PY2": _calc("sumx2py2", 2, 2),
    "SUMXMY2": _calc("sumxmy2", 2, 2),
    "LOG": _arity("LOG", 1, 2, lambda a: f"(np.log({a[0]}) / np.log({a[1]}))" if len(a) > 1 else f"np.log10({a[0]})"),
    "QUOTIENT": _calc("quotient", 2, 2),
    "EDATE": _calc("edate", 2, 2),
    "DATEDIF": _calc("datedif", 3, 3),
    "SUMPRODUCT": _calc("sumproduct", 1),
    # Information, text and other functions
    "ISTEXT": _calc("istext", 1, 1),
    "ISLOGICAL": _calc("islogical", 1, 1),
    "ISERR": _calc("iserr", 1, 1),
    "ISNONTEXT": _calc("isnontext", 1, 1),
    # calc.numbers skips text and blanks in the range, as GetNumberSequenceArray does.
    "PERCENTILE": _exact("PERCENTILE", 2, "np.percentile(calc.numbers({0}), np.asarray({1}, dtype=np.float64) * 100)"),
    "QUARTILE": _calc("quartile", 2, 2),
    "RANK": _calc("rank", 2, 3),
    "LARGE": _calc("large", 2, 2),
    "SMALL": _calc("small", 2, 2),
    # CORREL is identical to PEARSON (ScCorrel -> ScPearson -> CalculatePearsonCovar, interpr3.cxx).
    "CORREL": _calc("pearson", 2, 2),
    # COVAR is population covariance (ocCovar -> ScCovarianceP -> CalculatePearsonCovar, interpr3.cxx).
    "COVAR": _calc("covar", 2, 2),
    "COVARIANCE.S": _exact("COVARIANCE.S", 2, "calc.covar({0}, {1}, sample=True)"),
    "MODE": _calc("mode", 1),
    "AVERAGEA": _calc("averagea", 1),
    "TEXT": _arity("TEXT", 2, 2, _emit_text),
    "EVEN": _calc("even", 1, 1),
    "ODD": _calc("odd", 1, 1),
    "RAND": lambda _a: "np.float64(np.random.random())",
    "RANDBETWEEN": _exact("RANDBETWEEN", 2, "np.float64(np.random.randint(np.int64({0}), np.int64({1}) + 1))"),
    "XMATCH": _calc("xmatch", 2, 4),
    "WEEKDAY": _calc("weekday", 1, 2),
    "WEEKNUM": _calc("weeknum", 1, 2),
    "WORKDAY": _calc("workday", 2, 3),
    # Financial
    # Full prefixed key: an override is needed when a stripped add-in name is a GRAM_API built-in
    # with a different meaning. API DURATION is SC_OPCODE_PDURATION (core_resource.hrc:1653); the
    # other known case is CONVERT (API CONVERT is SC_OPCODE_CONVERT_OOO, core_resource.hrc:1873,
    # old OOO currency conversion, so a future calc.convert emitter needs the same prefixed key).
    "COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GETDURATION": _calc("duration", 5, 6),
    "DOLLARDE": _calc("dollarde", 2, 2),
    "DOLLARFR": _calc("dollarfr", 2, 2),
    "DURATION": _emit_duration,
    # GRAM_API spells the built-in EFFECT as EFFECTIVE (core_resource.hrc:1670); keep EFFECT
    # for Excel-style input and direct callers (GETEFFECT stays native via _NATIVE_DOUBLE_ADDINS).
    "EFFECT": _calc("effect", 2, 2),
    "EFFECTIVE": _calc("effect", 2, 2),
    "FVSCHEDULE": _calc("fvschedule", 2, 2),
    "INTRATE": _calc("intrate", 4, 5),
    "IPMT": _calc("ipmt", 4, 6),
    "ISPMT": _calc("ispmt", 4, 4),
    "MDURATION": _calc("mduration", 5, 6),
    "MIRR": _calc("mirr", 3, 3),
    "NOMINAL": _calc("nominal", 2, 2),
    "NPER": _calc("nper", 3, 5),
    "ODDFPRICE": _calc("oddfprice", 8, 9),
    "ODDFYIELD": _calc("oddfyield", 8, 9),
    "ODDLPRICE": _calc("oddlprice", 7, 8),
    "PPMT": _calc("ppmt", 4, 6),
    "RATE": _calc("rate", 3, 6),
    "SLN": _calc("sln", 3, 3),
    "SYD": _calc("syd", 4, 4),
    # GRAM_API spells RRI as ZGZ (core_resource.hrc:1662 RID_STRLIST_FUNCTION_NAMES_ENGLISH_API).
    "ZGZ": _calc("rri", 3, 3),
    # Dynamic array helpers (LO 24.8 / 25.8+); TRIMRANGE is Excel-only (_xlfn.TRIMRANGE)
    "FILTER": _calc("filter", 2, 3),
    "SORT": _calc("sort", 1, 3),
    "UNIQUE": _calc("unique", 1, 3),
    "SORTBY": _calc("sortby", 2),
    "VSTACK": _calc("vstack", 1),
    "HSTACK": _calc("hstack", 1),
    "TAKE": _calc("take", 1, 3),
    "DROP": _calc("drop", 2, 3),
    "CHOOSECOLS": _calc("choosecols", 2),
    "CHOOSEROWS": _calc("chooserows", 2),
    "TOCOL": _calc("tocol", 1, 3),
    "TOROW": _calc("torow", 1, 3),
    "WRAPROWS": _calc("wraprows", 2, 3),
    "WRAPCOLS": _calc("wrapcols", 2, 3),
    "EXPAND": _calc("expand", 2, 4),
    "SEQUENCE": _calc("sequence", 1, 4),
    "RANDARRAY": _calc("randarray", 0, 5),
    "TRIMRANGE": _calc("trimrange", 1, 3),
    # Financial, statistical, engineering and other functions
    "PMT": _calc("pmt", 3, 5),
    "FV": _calc("fv", 3, 5),
    "PV": _calc("pv", 3, 5),
    "MROUND": _calc("mround", 2, 2),
    "SUMSQ": _calc("sumsq", 1),
    "ISEVEN": _calc("iseven", 1, 1),
    "ISODD": _calc("isodd", 1, 1),
    "DAYS": _calc("days", 2, 2),
    "TIME": _calc("time", 3, 3),
    "TRIMMEAN": _calc("trimmean", 2, 2),
    "FORECAST": _calc("forecast", 3, 3),
    "CHOOSE": _calc("choose", 2),
    "ADDRESS": _calc("address", 2, 5),
    "YEARFRAC": _calc("yearfrac", 2, 3),
    "DAYS360": _calc("days360", 2, 3),
    "NETWORKDAYS.INTL": _calc("networkdays_intl", 2, 4),
    "WORKDAY.INTL": _calc("workday_intl", 2, 4),
    "XOR": _calc("xor", 1),
    "XIRR": _calc("xirr", 2, 3),
    "XNPV": _calc("xnpv", 3, 3),
    "YIELDDISC": _calc("yielddisc", 4, 5),
    "YIELDMAT": _calc("yieldmat", 5, 6),
    "NA": lambda _a: "calc.na()",
    "AGGREGATE": _arity("AGGREGATE", 3, None, _emit_aggregate),
    "BASE": _calc("base", 2, 3),
    "DECIMAL": _calc("decimal", 2, 2),
    "BIN2DEC": _calc("bin2dec", 1, 1),
    "BIN2HEX": _calc("bin2hex", 1, 2),
    "BIN2OCT": _calc("bin2oct", 1, 2),
    "DEC2BIN": _calc("dec2bin", 1, 2),
    "DEC2HEX": _calc("dec2hex", 1, 2),
    "DEC2OCT": _calc("dec2oct", 1, 2),
    "HEX2BIN": _calc("hex2bin", 1, 2),
    "HEX2DEC": _calc("hex2dec", 1, 1),
    "HEX2OCT": _calc("hex2oct", 1, 2),
    "OCT2BIN": _calc("oct2bin", 1, 2),
    "OCT2DEC": _calc("oct2dec", 1, 1),
    "OCT2HEX": _calc("oct2hex", 1, 2),
    "MULTINOMIAL": _calc("multinomial", 1),
    "SERIESSUM": _calc("seriessum", 4, 4),
    "FREQUENCY": _calc("frequency", 2, 2),
    "GROWTH": _calc("growth", 1, 4),
    "AREAS": _calc("areas", 1, 1),
    "CHAR": _calc("char", 1, 1),
    "CODE": _calc("code", 1, 1),
    "DAVERAGE": _calc("daverage", 3, 3),
    "DCOUNT": _calc("dcount", 3, 3),
    "DMAX": _calc("dmax", 3, 3),
    "DMIN": _calc("dmin", 3, 3),
    "DSUM": _calc("dsum", 3, 3),
    "DCOUNTA": _calc("dcounta", 3, 3),
    "DGET": _calc("dget", 3, 3),
    "DPRODUCT": _calc("dproduct", 3, 3),
    "DSTDEV": _calc("dstdev", 3, 3),
    "DSTDEVP": _calc("dstdevp", 3, 3),
    "DVAR": _calc("dvar", 3, 3),
    "DVARP": _calc("dvarp", 3, 3),
    "ISOWEEKNUM": _calc("isoweeknum", 1, 1),
    "FACTDOUBLE": _calc("factdouble", 1, 1),
    "COMBINA": _calc("combina", 2, 2),
    "AVEDEV": _calc("avedev", 1),
    "GEOMEAN": _calc("geomean", 1),
    "HARMEAN": _calc("harmean", 1),
    "NPV": _calc("npv", 2),
    "IRR": _calc("irr", 1, 2),
    "DEVSQ": _calc("devsq", 1),
    "KURT": _calc("kurt", 1),
    "SKEW": _calc("skew", 1),
    "SLOPE": _calc("slope", 2, 2),
    "INTERCEPT": _calc("intercept", 2, 2),
    "RSQ": _calc("rsq", 2, 2),
    "STEYX": _calc("steyx", 2, 2),
    "ACOT": _calc("acot", 1, 1),
    "ACOTH": _calc("acoth", 1, 1),
    "COT": _calc("cot", 1, 1),
    "COTH": _calc("coth", 1, 1),
    "CSC": _calc("csc", 1, 1),
    "CSCH": _calc("csch", 1, 1),
    "SEC": _calc("sec", 1, 1),
    "SECH": _calc("sech", 1, 1),
    "STDEVA": _calc("stdeva", 1),
    "STDEVPA": _calc("stdevpa", 1),
    "VARA": _calc("vara", 1),
    "VARPA": _calc("varpa", 1),
    "MAXA": _calc("maxa", 1),
    "MINA": _calc("mina", 1),
    "EXPONDIST": _calc("expondist", 2, 3),
    "FDIST": _calc("fdist", 3, 3),
    "FINV": _calc("finv", 3, 3),
    "FISHER": _calc("fisher", 1, 1),
    "FISHERINV": _calc("fisherinv", 1, 1),
    "GAMMA": _calc("gamma", 1, 1),
    "GAMMADIST": _calc("gammadist", 3, 4),
    "GAMMAINV": _calc("gammainv", 3, 3),
    "GAMMALN": _calc("gammaln", 1, 1),
    "GAUSS": _calc("gauss", 1, 1),
    "HYPGEOMDIST": _calc("hypgeomdist", 4, 4),
    "LOGINV": _calc("loginv", 3, 3),
    "LOGNORMDIST": _calc("lognormdist", 3, 4),
    "NEGBINOMDIST": _calc("negbinomdist", 3, 3),
    "NORMDIST": _calc("normdist", 3, 4),
    "ERF": _calc("erf", 1, 2),
    "ERFC": _calc("erfc", 1, 1),
    "DELTA": _calc("delta", 1, 2),
    "GESTEP": _calc("gestep", 1, 2),
    "SQRTPI": _calc("sqrtpi", 1, 1),
    "BITAND": _calc("bitand", 2, 2),
    "BITOR": _calc("bitor", 2, 2),
    "BITXOR": _calc("bitxor", 2, 2),
    "BITLSHIFT": _calc("bitlshift", 2, 2),
    "BITRSHIFT": _calc("bitrshift", 2, 2),
    "COMPLEX": _calc("complex", 2, 3),
    "IMABS": _calc("imabs", 1, 1),
    "IMAGINARY": _calc("imaginary", 1, 1),
    "IMARGUMENT": _calc("imargument", 1, 1),
    "IMCONJUGATE": _calc("imconjugate", 1, 1),
    "IMCOS": _calc("imcos", 1, 1),
    "IMDIV": _calc("imdiv", 2, 2),
    "IMEXP": _calc("imexp", 1, 1),
    "IMLN": _calc("imln", 1, 1),
    "IMLOG10": _calc("imlog10", 1, 1),
    "IMLOG2": _calc("imlog2", 1, 1),
    "IMPOWER": _calc("impower", 2, 2),
    "IMPRODUCT": _calc("improduct", 1),
    "IMREAL": _calc("imreal", 1, 1),
    "IMSIN": _calc("imsin", 1, 1),
    "BESSELK": _calc("besselk", 2, 2),
    "BESSELY": _calc("bessely", 2, 2),
    "EUROCONVERT": _calc("euroconvert", 3, 5),
    "IMCOSH": _calc("imcosh", 1, 1),
    "IMCOT": _calc("imcot", 1, 1),
    "IMCSC": _calc("imcsc", 1, 1),
    "IMCSCH": _calc("imcsch", 1, 1),
    "IMSEC": _calc("imsec", 1, 1),
    "IMSECH": _calc("imsech", 1, 1),
    "IMSINH": _calc("imsinh", 1, 1),
    "IMSQRT": _calc("imsqrt", 1, 1),
    "IMSUB": _calc("imsub", 2, 2),
    "IMSUM": _calc("imsum", 1),
    "IMTAN": _calc("imtan", 1, 1),
    "IMTANH": _calc("imtanh", 1, 1),
    # Matrix and regression
    "LINEST": _calc("linest", 1, 4),
    "LOGEST": _calc("logest", 1, 4),
    "MDETERM": _calc("mdeterm", 1, 1),
    "MINVERSE": _calc("minverse", 1, 1),
    "MMULT": _calc("mmult", 2, 2),
    "MTRANS": _calc("mtrans", 1, 1),
    "MUNIT": _calc("munit", 1, 1),
    "TREND": _calc("trend", 1, 4),
    "BETADIST": _calc("betadist", 3, 5),
    "BETAINV": _calc("betainv", 3, 5),
    "BINOMDIST": _calc("binomdist", 4, 4),
    "CHIDIST": _calc("chidist", 2, 2),
    "CHIINV": _calc("chiinv", 2, 2),
    "CONFIDENCE": _calc("confidence", 3, 3),
    "CRITBINOM": _calc("critbinom", 3, 3),
    "NORMINV": _calc("norminv", 3, 3),
    "NORMSDIST": _calc("normsdist", 1, 1),
    "NORMSINV": _calc("normsinv", 1, 1),
    "PEARSON": _calc("pearson", 2, 2),
    "PERCENTRANK": _calc("percentrank", 2, 3),
    "PERMUT": _calc("permut", 2, 2),
    "POISSON": _calc("poisson", 2, 3),
    "PROB": _calc("prob", 3, 4),
    "STANDARDIZE": _calc("standardize", 3, 3),
    "TDIST": _calc("tdist", 3, 3),
    "TINV": _calc("tinv", 2, 2),
    "TTEST": _calc("ttest", 4, 4),
    "WEIBULL": _calc("weibull", 3, 4),
    "ZTEST": _calc("ztest", 2, 3),
    "ASC": _calc("asc", 1, 1),
    # Excel 2010 dotted aliases
    "BINOM.INV": _calc("binom_inv", 3, 3),
    "CHISQ.DIST.RT": _calc("chisq_dist_rt", 2, 2),
    "CHISQ.INV.RT": _calc("chisq_inv_rt", 2, 2),
    "CONFIDENCE.NORM": _calc("confidence_norm", 3, 3),
    "ERF.PRECISE": _calc("erf_precise", 1, 1),
    "ERFC.PRECISE": _calc("erfc_precise", 1, 1),
    "F.DIST.RT": _calc("f_dist_rt", 3, 3),
    "F.INV.RT": _calc("f_inv_rt", 3, 3),
    "FORECAST.LINEAR": _calc("forecast_linear", 3, 3),
    "GAMMALN.PRECISE": _calc("gammaln_precise", 1, 1),
    "MODE.SNGL": _calc("mode_sngl", 1),
    "NORM.INV": _calc("norm_inv", 3, 3),
    "NORM.S.DIST": _exact("NORM.S.DIST", 2, "calc.normdist({0}, 0, 1, {1})"),
    "NORM.S.INV": _calc("norm_s_inv", 1, 1),
    "PERCENTRANK.INC": _calc("percentrank_inc", 2, 3),
    "QUARTILE.INC": _calc("quartile_inc", 2, 2),
    "RANK.EQ": _calc("rank_eq", 2, 3),
    "T.INV.2T": _calc("t_inv_2t", 2, 2),
    "Z.TEST": _calc("z_test", 2, 3),
}


def _in_formula_order(range_names: list[str], ast: Any) -> list[str]:
    """*range_names* in the order their references appear in the formula, so the code reads
    data[0], data[1], ... left to right. A cell passed as a one-cell range (A1:A1) takes the place
    of A1; a name the formula does not spell keeps its relative place at the end."""
    spelled = [_range_key(_split_trim_ref(n.address)[0]) for n in ast if isinstance(n, RangeNode)]

    def position(name: str) -> int:
        key = _range_key(name)
        if key not in spelled and ":" in key:
            head, _sep, tail = key.rpartition(":")
            sheet, _dot, first = head.rpartition(".")
            if first == tail.rpartition(".")[2]:
                key = f"{sheet}.{first}" if sheet else first
        return spelled.index(key) if key in spelled else len(spelled)

    return sorted(range_names, key=position)


def _emit_with_ranges(
    ast: Any,
    cell_addr: str,
    keep: list[str] | None,
    flags: list[str] | None = None,
    names: Mapping[str, str] | None = None,
    text_cells: Collection[str] = (),
    sheet_name: str = "",
) -> tuple[_CodegenState, str]:
    """Register the formula's ranges in order (or exactly the ranges in *keep*, then the ISBLANK
    flags in *flags*), then emit the code."""
    state = _CodegenState(cell_addr, names, text_cells, sheet_name)
    if keep is None:
        for node in ast:
            if isinstance(node, RangeNode):
                state.add_range(node.address)
    else:
        for name in keep:
            state.add_range(name)
        for name in flags or []:
            state.add_flag(name)
    state.root = ast
    return state, _emit_expr(ast, state)


# Helpers whose text matching follows the document's search settings (wildcards, regular
# expressions, case, whole cell): criteria, exact VLOOKUP/HLOOKUP, and SEARCH.
_SEARCH_SETTING_CALL_RE = re.compile(
    r"\bcalc\.(?:vlookup|hlookup|search|matches|mask|countifs?|sumifs?|averageifs?|maxifs|minifs"
    r"|daverage|dcounta?|dget|dmax|dmin|dproduct|dstdevp?|dsum|dvarp?)\("
)


# Functions that read a left-out argument, as in SUM(A1:A3;) or MATCH(A1;B1:B9;), as 0
# (svMissing in ScInterpreter::GetDouble, interpr4.cxx); COUNT(3;) is 2. Each was checked in LibreOffice 26.8.
_LEFT_OUT_IS_ZERO = frozenset({
    "AND", "AVERAGE", "COUNT", "COUNTA", "FV", "HLOOKUP", "INDEX", "IPMT", "LEFT", "MATCH", "MAX",
    "MIN", "NPER", "OR", "PMT", "POWER", "PPMT", "PRODUCT", "PV", "RATE", "RIGHT", "ROUND",
    "ROUNDDOWN", "ROUNDUP", "SUM", "TRUNC", "VLOOKUP",
})


def _fill_left_out_arguments(ast: Any) -> None:
    """Write 0 for a left-out argument where Calc reads it as 0. IF(A1>0;5;) and IFERROR(A1;) are not
    among them: they give an empty value, so the cell shows 0 but a test of it for "" is true."""
    for node in ast:
        if not isinstance(node, FunctionNode):
            continue
        name = str(node.tvalue).upper().replace("_XLFN.", "").removeprefix(_ANALYSIS_ADDIN_PREFIX)
        if name in _LEFT_OUT_IS_ZERO:
            # The text of LEFT and RIGHT is read as "", so only their count is filled in.
            for arg in (node.args or [])[1 if name in ("LEFT", "RIGHT") else 0 :]:
                if isinstance(arg, OperandNode) and arg.tsubtype == "none":
                    arg.token.tvalue, arg.token.tsubtype = "0", "number"


def code_compiles(code: str) -> bool:
    """Whether Python accepts the expression *code*.

    Python refuses more than 200 nested brackets, and generated code has one pair per operation.
    """
    try:
        compile(code, "<formula>", "eval")
    except (SyntaxError, RecursionError, MemoryError):
        return False
    return True


def translate_formula(
    formula: str,
    cell_addr: str,
    *,
    functions_only: bool = False,
    search_mode: str = "",
    names: Mapping[str, str] | None = None,
    text_cells: Collection[str] = (),
    sheet_name: str = "",
) -> TranslationResult:
    """Parse and codegen one Calc formula to ``result = …`` Python.

    With ``functions_only=True`` a formula that calls no function returns
    ``ok=False``, ``reason=None``, ``has_function=False`` without generating code.
    The import keeps such formulas native, and skipping codegen keeps a long
    operator chain (``=A1+A2+…``) from running out of recursion and being reported
    as a failure. The pre-pass walk and the codegen recurse the AST; a
    ``RecursionError`` from a very deep formula escapes to the caller.

    ``search_mode`` is the document's search settings (see ``document_search_mode``); when it is
    not Calc's default, code that matches text is run inside ``calc.searching``.

    ``names`` maps the document's named ranges (upper-case name) to their absolute addresses, so a
    named column in a one-value position can be intersected like a literal range.

    ``text_cells`` are the cells of the formula's own sheet that hold text ("A1"): arithmetic on
    one of them reads the number in the text, and a comparison with one uses Calc's rules.
    ``sheet_name`` is the formula's own sheet so a self-qualified ref matches ``text_cells``.
    """
    if not formula or not formula.strip().startswith("="):
        return TranslationResult(ok=False, reason="PARSE_ERROR")

    if has_table_item(formula):
        # The parser would split Sales[[#Headers];[Price]] at its semicolon.
        return TranslationResult(ok=False, reason="PARSE_ERROR")
    normalized = normalize_lo_formula_for_parse(formula)
    try:
        ast = parse_formula(normalized)
    except (SyntaxError, ValueError, IndexError):
        return TranslationResult(ok=False, reason="PARSE_ERROR")
    _fill_left_out_arguments(ast)

    has_function: bool | None = None
    try:
        found_function = any(isinstance(node, FunctionNode) for node in ast)
        has_function = found_function
        if functions_only and not found_function:
            return TranslationResult(ok=False, has_function=False)
        state, body = _emit_with_ranges(ast, cell_addr, None, names=names, text_cells=text_cells, sheet_name=sheet_name)
        # Emit again when intersection added a range (a bare data spelled before it may now
        # mean the list of ranges) or left one unread.
        if state.used != set(state._ranges) or len(state._ranges) != len({_range_key(_split_trim_ref(n.address)[0]) for n in ast if isinstance(n, RangeNode)}):
            # An intersected range is not read: emit again without it so =PY() is not passed it. The
            # cells read instead are registered up front too, so every reference is spelled data[i].
            keep = _in_formula_order([name for name in state._range_names if _range_key(name) in state.used], ast)
            state, body = _emit_with_ranges(ast, cell_addr, keep, names=names, text_cells=text_cells, sheet_name=sheet_name)
        if len(state.flag_names) > _MAX_BLANK_FLAGS:
            raise TranslationError("UNSUPPORTED_FUNCTION", f"more than {_MAX_BLANK_FLAGS} single cells tested for blank stay native")
        if state.flag_names:
            # The ISBLANK flags follow the ranges, so emit again with all of them known: every
            # argument is then spelled data[i] at its final place.
            keep = [name for name in state._range_names if _range_key(name) in state.used]
            state, body = _emit_with_ranges(ast, cell_addr, keep, state.flag_names, names=names, text_cells=text_cells, sheet_name=sheet_name)
    except TranslationError as exc:
        return TranslationResult(ok=False, reason=exc.reason, has_function=has_function, function=exc.function)
    except IndexError:
        return TranslationResult(ok=False, reason="UNSUPPORTED_ARITY", has_function=has_function)
    except (ValueError, TypeError):
        return TranslationResult(ok=False, reason="PARSE_ERROR", has_function=has_function)

    if search_mode and _SEARCH_SETTING_CALL_RE.search(body):
        body = f"calc.searching({search_mode!r}, lambda: {body})"
    if not code_compiles(body):
        return TranslationResult(ok=False, reason="PARSE_ERROR", has_function=has_function)
    return TranslationResult(ok=True, code=body, data_ranges=state.data_ranges, has_function=has_function)
