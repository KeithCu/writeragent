# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bad inputs for calc helpers whose names start with I–M.

Each row is text, blank (None), zero, or out of range, and only when that
call is not already asserted elsewhere. Helpers report a spreadsheet error
either as NaN (#NUM! / #DIV/0! / #VALUE!, depending on the function) or as a
``#...`` token. Rows in ``_BAD_INPUTS`` return NaN or a ``#...`` token. Rows in ``_RAISES`` propagate exceptions. A
finite number or a boolean is the accepted result for that input.
"""

from __future__ import annotations

import datetime as dt
import math
import warnings

import numpy as np
import pandas as pd
import pytest

import plugin.scripting.calc_functions as calc
from plugin.contrib.compiled_python_executor._gates import InterpreterError
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import CalcErrorValue, DIV0_NAN, NA_NAN, VALUE_NAN, nan_error_code
from plugin.contrib.compiled_python_executor.executor import CompiledPythonExecutor
from plugin.scripting.venv.to_wire import to_wire

_NAN = object()
_INF = float("inf")
_DATE = (43831, 43983)


def _plain_number(value: object) -> float | None:
    """Number behind a float, int, or a plain numeric string.

    Complex helpers stringify an integer-valued coefficient as ``1`` or ``0``
    (``_complex_coeff``). The table stores the number ``1.0`` / ``0.0``.
    Compare the value, not the spelling. Bool is an int subclass and is not
    a numeric cell. Error tokens such as ``#VALUE!`` are not numbers.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value and not value.startswith("#"):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _same(got: object, expected: object) -> bool:
    if expected is _NAN:
        number = _plain_number(got)
        return number is not None and math.isnan(number)
    if isinstance(expected, list):
        if not isinstance(got, list) or len(got) != len(expected):
            return False
        return all(_same(item, exp) for item, exp in zip(got, expected))
    left = _plain_number(got)
    right = _plain_number(expected)
    if left is not None and right is not None:
        if math.isnan(left) or math.isnan(right):
            return math.isnan(left) and math.isnan(right)
        if math.isinf(left) or math.isinf(right):
            return math.isinf(left) and math.isinf(right) and (left > 0) == (right > 0)
        return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)
    return bool(got == expected)


# (label, function, args, expected). _NAN is a non-finite float result.
_BAD_INPUTS: list[tuple[str, str, tuple[object, ...], object]] = [
    # Complex magnitude / parts return NaN for text and blank.
    ("imabs-zero", "imabs", (0,), 0.0),
    ("imabs-inf", "imabs", (_INF,), _NAN),
    ("imaginary-zero", "imaginary", (0,), 0.0),
    ("imaginary-inf", "imaginary", (_INF,), 0.0),
    ("imargument-zero", "imargument", (0,), _NAN),
    ("imargument-inf", "imargument", (_INF,), 0.0),
    ("imreal-zero", "imreal", (0,), 0.0),
    ("imreal-inf", "imreal", (_INF,), _NAN),
    # Complex string helpers return #VALUE! when the text is not a complex number.
    ("imconjugate-text", "imconjugate", ("text",), "#VALUE!"),
    ("imconjugate-blank", "imconjugate", (None,), "#VALUE!"),
    ("imconjugate-zero", "imconjugate", (0,), 0.0),
    ("imconjugate-inf", "imconjugate", (_INF,), "#VALUE!"),
    ("imcos-text", "imcos", ("text",), "#VALUE!"),
    ("imcos-blank", "imcos", (None,), "#VALUE!"),
    ("imcos-zero", "imcos", (0,), 1.0),
    ("imcos-inf", "imcos", (_INF,), "#VALUE!"),
    ("imcosh-text", "imcosh", ("text",), "#VALUE!"),
    ("imcosh-blank", "imcosh", (None,), "#VALUE!"),
    ("imcosh-zero", "imcosh", (0,), 1.0),
    ("imcosh-inf", "imcosh", (_INF,), "#VALUE!"),
    ("imcot-text", "imcot", ("text",), "#VALUE!"),
    ("imcot-blank", "imcot", (None,), "#VALUE!"),
    ("imcot-zero", "imcot", (0,), "#VALUE!"),
    ("imcot-inf", "imcot", (_INF,), "#VALUE!"),
    ("imcsc-text", "imcsc", ("text",), "#VALUE!"),
    ("imcsc-blank", "imcsc", (None,), "#VALUE!"),
    ("imcsc-zero", "imcsc", (0,), "#VALUE!"),
    ("imcsc-inf", "imcsc", (_INF,), "#VALUE!"),
    ("imcsch-text", "imcsch", ("text",), "#VALUE!"),
    ("imcsch-blank", "imcsch", (None,), "#VALUE!"),
    ("imcsch-zero", "imcsch", (0,), "#VALUE!"),
    ("imcsch-inf", "imcsch", (_INF,), 0.0),
    ("imexp-text", "imexp", ("text",), "#VALUE!"),
    ("imexp-blank", "imexp", (None,), "#VALUE!"),
    ("imexp-inf", "imexp", (_INF,), "#VALUE!"),
    ("imln-text", "imln", ("text",), "#VALUE!"),
    ("imln-blank", "imln", (None,), "#VALUE!"),
    ("imln-inf", "imln", (_INF,), "#VALUE!"),
    ("imlog10-text", "imlog10", ("text",), "#VALUE!"),
    ("imlog10-blank", "imlog10", (None,), "#VALUE!"),
    ("imlog10-inf", "imlog10", (_INF,), "#VALUE!"),
    ("imlog2-text", "imlog2", ("text",), "#VALUE!"),
    ("imlog2-blank", "imlog2", (None,), "#VALUE!"),
    ("imlog2-inf", "imlog2", (_INF,), "#VALUE!"),
    ("imsec-text", "imsec", ("text",), "#VALUE!"),
    ("imsec-blank", "imsec", (None,), "#VALUE!"),
    ("imsec-zero", "imsec", (0,), 1.0),
    ("imsec-inf", "imsec", (_INF,), "#VALUE!"),
    ("imsech-text", "imsech", ("text",), "#VALUE!"),
    ("imsech-blank", "imsech", (None,), "#VALUE!"),
    ("imsech-zero", "imsech", (0,), 1.0),
    ("imsech-inf", "imsech", (_INF,), 0.0),
    ("imsin-text", "imsin", ("text",), "#VALUE!"),
    ("imsin-blank", "imsin", (None,), "#VALUE!"),
    ("imsin-inf", "imsin", (_INF,), "#VALUE!"),
    ("imsinh-text", "imsinh", ("text",), "#VALUE!"),
    ("imsinh-blank", "imsinh", (None,), "#VALUE!"),
    ("imsinh-zero", "imsinh", (0,), 0.0),
    ("imsinh-inf", "imsinh", (_INF,), "#VALUE!"),
    ("imsqrt-text", "imsqrt", ("text",), "#VALUE!"),
    ("imsqrt-blank", "imsqrt", (None,), "#VALUE!"),
    ("imsqrt-zero", "imsqrt", (0,), 0.0),
    ("imsqrt-inf", "imsqrt", (_INF,), "#VALUE!"),
    ("imtan-text", "imtan", ("text",), "#VALUE!"),
    ("imtan-blank", "imtan", (None,), "#VALUE!"),
    ("imtan-zero", "imtan", (0,), 0.0),
    ("imtan-inf", "imtan", (_INF,), "#VALUE!"),
    ("imtanh-text", "imtanh", ("text",), "#VALUE!"),
    ("imtanh-blank", "imtanh", (None,), "#VALUE!"),
    ("imtanh-zero", "imtanh", (0,), 0.0),
    ("imtanh-inf", "imtanh", (_INF,), 1.0),
    ("imdiv-text", "imdiv", ("text", "1"), "#VALUE!"),
    ("imdiv-blank", "imdiv", (None, "1"), "#VALUE!"),
    ("imdiv-zero", "imdiv", ("1", 0), "#VALUE!"),
    ("imdiv-inf", "imdiv", ("1", _INF), 0.0),
    ("imsub-text", "imsub", ("text", "1"), "#VALUE!"),
    ("imsub-blank", "imsub", (None, "1"), "#VALUE!"),
    ("imsub-zero", "imsub", ("1", 0), 1.0),
    ("imsub-inf", "imsub", ("1", _INF), "#VALUE!"),
    # 0**negative and a finite base to inf return #VALUE! instead of raising ZeroDivisionError.
    ("impower-text", "impower", ("text", 2), "#VALUE!"),
    ("impower-blank", "impower", (None, 2), "#VALUE!"),
    ("impower-zero-neg", "impower", (0, -1), "#VALUE!"),
    ("impower-inf", "impower", ("1+i", _INF), "#VALUE!"),
    ("improduct-text", "improduct", ("text",), "#VALUE!"),
    # An empty ComplexList is Complex(0) for both the sum and the product.
    ("improduct-blank", "improduct", (None,), 0.0),
    ("improduct-zero", "improduct", (0,), 0.0),
    ("improduct-inf", "improduct", (_INF,), "#VALUE!"),
    ("imsum-text", "imsum", ("text",), "#VALUE!"),
    ("imsum-blank", "imsum", (None,), 0.0),
    ("imsum-zero", "imsum", (0,), 0.0),
    ("imsum-inf", "imsum", (_INF,), "#VALUE!"),
    ("intercept-text", "intercept", (["text", "b"], [1.0, 2.0]), _NAN),
    ("intercept-blank", "intercept", ([None, None], [1.0, 2.0]), _NAN),
    ("intercept-zero", "intercept", ([0.0, 0.0], [0.0, 0.0]), _NAN),
    ("intercept-inf", "intercept", ([_INF, _INF], [1.0, 2.0]), _NAN),
    ("intrate-zero-investment", "intrate", (_DATE[0], _DATE[1], 0, 105), _NAN),
    ("intrate-inf-redemption", "intrate", (_DATE[0], _DATE[1], 100, _INF), _NAN),
    ("ipmt-zero-per", "ipmt", (0.1, 0, 3, 8000), _NAN),
    ("ipmt-per-inf", "ipmt", (0.1, _INF, 3, 8000), _NAN),
    ("ipmt-type-inf", "ipmt", (0.1, 1, 3, 8000, 0, _INF), _NAN),
    ("irr-blank", "irr", ([None, None],), _NAN),
    # All zeros: f and df are 0, so ScIRR never shrinks the step and
    # pushes NoConvergence. A convergence check on NPV alone would accept the
    # guess 0.1, because NPV is 0 at every rate.
    ("irr-zero", "irr", ([0, 0, 0],), _NAN),
    ("irr-inf", "irr", ([_INF, -_INF],), _NAN),
    ("irr-guess-inf", "irr", ([-100, 110], _INF), _NAN),
    ("isblank-text", "isblank", ("text",), False),
    ("isblank-zero", "isblank", (0,), False),
    ("isblank-inf", "isblank", (_INF,), False),
    ("iserr-text", "iserr", ("text",), False),
    ("iserr-blank", "iserr", (None,), False),
    ("iserr-zero", "iserr", (0,), False),
    ("iserr-num", "iserr", ("#NUM!",), True),
    ("iserr-div0", "iserr", ("#DIV/0!",), True),
    ("iserr-value", "iserr", ("#VALUE!",), True),
    ("iserr-na", "iserr", ("#N/A",), False),
    ("iserror-text", "iserror", ("text",), False),
    ("iserror-blank", "iserror", (None,), False),
    ("iserror-zero", "iserror", (0,), False),
    ("iserror-value", "iserror", ("#VALUE!",), True),
    ("iserror-div0", "iserror", ("#DIV/0!",), True),
    ("iserror-num", "iserror", ("#NUM!",), True),
    ("iseven-text", "iseven", ("text",), False),
    ("iseven-blank", "iseven", (None,), False),
    ("iseven-zero", "iseven", (0,), True),
    ("islogical-text", "islogical", ("text",), False),
    ("islogical-blank", "islogical", (None,), False),
    ("islogical-zero", "islogical", (0,), False),
    ("islogical-inf", "islogical", (_INF,), False),
    ("isna-text", "isna", ("text",), False),
    ("isna-zero", "isna", (0,), False),
    ("isna-inf", "isna", (_INF,), False),
    ("isnontext-text", "isnontext", ("text",), False),
    ("isnontext-blank", "isnontext", (None,), True),
    ("isnontext-zero", "isnontext", (0,), True),
    ("isnontext-value", "isnontext", ("#VALUE!",), True),
    ("isnumber-text", "isnumber", ("text",), False),
    ("isnumber-blank", "isnumber", (None,), False),
    ("isnumber-zero", "isnumber", (0,), True),
    ("isnumber-inf", "isnumber", (_INF,), True),
    ("isnumber-nan", "isnumber", (float("nan"),), False),
    ("isodd-text", "isodd", ("text",), False),
    ("isodd-blank", "isodd", (None,), False),
    ("isodd-zero", "isodd", (0,), False),
    ("isoweeknum-text", "isoweeknum", ("text",), _NAN),
    ("isoweeknum-blank", "isoweeknum", (None,), _NAN),
    ("isoweeknum-zero", "isoweeknum", (0,), 52.0),
    ("isoweeknum-inf", "isoweeknum", (_INF,), _NAN),
    ("ispmt-zero-rate", "ispmt", (0, 1, 12, 1000), 0.0),
    ("ispmt-rate-inf", "ispmt", (_INF, 1, 12, 1000), -_INF),
    ("istext-text", "istext", ("text",), True),
    ("istext-blank", "istext", (None,), False),
    ("istext-zero", "istext", (0,), False),
    ("istext-value", "istext", ("#VALUE!",), False),
    ("jis-text", "jis", ("text",), "ｔｅｘｔ"),
    ("jis-blank", "jis", (None,), ""),
    ("jis-zero", "jis", (0,), "０"),
    ("jis-inf", "jis", (_INF,), "ｉｎｆ"),
    ("kurt-blank", "kurt", ([None, None, None, None],), _NAN),
    ("kurt-inf", "kurt", ([_INF, 1, 2, 3],), _NAN),
    ("large-blank", "large", ([None, ""], 1), _NAN),
    ("large-zero-k", "large", ([1, 2, 3], 0), _NAN),
    ("large-oor-k", "large", ([1, 2, 3], 9), _NAN),
    ("linest-text", "linest", (["text", "b"],), "Err:502"),
    ("linest-blank", "linest", ([None, None],), "Err:502"),
    ("linest-zero", "linest", ([0, 0],), [0.0, 0.0]),
    ("linest-inf", "linest", ([_INF, 1],), [_NAN, _NAN]),
    ("linest-scalar-x", "linest", (5, 3), "Err:504"),
    ("linest-one-sample", "linest", ([5], [3]), "Err:504"),
    ("logest-blank", "logest", ([None, None],), "Err:502"),
    ("logest-inf", "logest", ([_INF, 1],), [_NAN, _NAN]),
    ("logest-scalar-x", "logest", (5, 3), "Err:504"),
    ("loginv-zero", "loginv", (0, 0, 1), _NAN),
    ("loginv-inf", "loginv", (_INF, 0, 1), _NAN),
    ("loginv-sd-zero", "loginv", (0.5, 0, 0), _NAN),
    ("lognormdist-zero", "lognormdist", (0, 0, 1), 0.0),
    ("lognormdist-inf", "lognormdist", (_INF, 0, 1), 1.0),
    ("lognormdist-sd-zero", "lognormdist", (1, 0, 0), _NAN),
    ("lognormdist-blank-flag", "lognormdist", (1, 0, 1, None), 1 / math.sqrt(2 * math.pi)),
    ("lookup-text", "lookup", ("text", [1, 2, 3]), "#N/A"),
    ("lookup-blank", "lookup", (None, [1, 2, 3]), "#N/A"),
    ("lookup-oor", "lookup", (99, [1, 2, 3]), 3),
    ("lookup-vector-blank", "lookup", (1, [None, None]), "#N/A"),
    ("maxa-text", "maxa", ("text",), 0.0),
    ("maxa-blank", "maxa", (None,), 0.0),
    ("maxa-zero", "maxa", (0,), 0.0),
    ("maxa-inf", "maxa", (_INF,), _INF),
    ("mdeterm-blank", "mdeterm", ([[None, None], [None, None]],), _NAN),
    ("mdeterm-zero", "mdeterm", ([[0, 0], [0, 0]],), 0.0),
    ("mdeterm-inf", "mdeterm", ([[_INF, 1], [1, 1]],), _INF),
    ("mduration-zero-frequency", "mduration", (_DATE[0], _DATE[1], 0.08, 0.09, 0), _NAN),
    ("mina-text", "mina", ("text",), 0.0),
    ("mina-blank", "mina", (None,), 0.0),
    ("mina-zero", "mina", (0,), 0.0),
    ("mina-inf", "mina", (_INF,), _INF),
    ("minverse-text", "minverse", ([["text", 1], [1, 1]],), "#VALUE!"),
    ("minverse-blank", "minverse", ([[None, None], [None, None]],), [[_NAN, _NAN], [_NAN, _NAN]]),
    ("minverse-zero", "minverse", ([[0, 0], [0, 0]],), "#VALUE!"),
    ("minverse-rect", "minverse", ([[1, 2, 3]],), "#VALUE!"),
    ("mirr-zero", "mirr", ([0, 0, 0], 0.1, 0.1), _NAN),
    ("mirr-inf", "mirr", ([_INF, -1], 0.1, 0.1), _NAN),
    ("mirr-rate-neg-one", "mirr", ([-100, 39, 59], -1, 0.1), _NAN),
    ("mmult-text", "mmult", ([["text"]], [[1]]), "#VALUE!"),
    ("mmult-blank", "mmult", ([[None]], [[1]]), [[_NAN]]),
    ("mmult-zero", "mmult", ([[0]], [[0]]), [[0.0]]),
    ("mmult-inf", "mmult", ([[_INF]], [[1]]), [[_INF]]),
    ("mmult-shape", "mmult", ([[1, 2]], [[1, 2]]), "#VALUE!"),
    ("mode-text", "mode", (["text", "text"],), "#VALUE!"),
    ("mode-blank", "mode", ([None, None],), "#VALUE!"),
    ("mode-zero", "mode", ([0, 0, 1],), 0),
    ("mode-inf", "mode", ([_INF, _INF, 1],), _INF),
    # Non-finite MROUND returns NaN without raising from math.floor. Zero multiple is already tested.
    ("mround-inf", "mround", (_INF, 1), _NAN),
    ("mround-nan", "mround", (float("nan"), 1), _NAN),
    ("mtrans-text", "mtrans", ([["text", "b"], ["c", "d"]],), [["text", "c"], ["b", "d"]]),
    ("mtrans-blank", "mtrans", ([[None, None], [None, None]],), [[None, None], [None, None]]),
    ("mtrans-zero", "mtrans", ([[0, 0], [0, 0]],), [[0, 0], [0, 0]]),
    ("mtrans-scalar", "mtrans", (0,), 0),
    ("multinomial-zero", "multinomial", (0,), 1.0),
    ("multinomial-neg", "multinomial", (-1,), _NAN),
    ("munit-text", "munit", ("text",), "#VALUE!"),
    ("munit-blank", "munit", (None,), "#VALUE!"),
    ("munit-zero", "munit", (0,), "#VALUE!"),
    ("munit-neg", "munit", (-1,), "#VALUE!"),
    ("munit-inf", "munit", (_INF,), "#VALUE!"),
]


@pytest.mark.parametrize(
    "label,name,args,expected",
    _BAD_INPUTS,
    ids=[row[0] for row in _BAD_INPUTS],
)
def test_i_m_bad_inputs(label: str, name: str, args: tuple[object, ...], expected: object) -> None:
    got = getattr(calc, name)(*args)
    assert _same(got, expected), f"{label}: {name}{args!r} -> {got!r}"


_RAISES: list[tuple[str, str, tuple[object, ...], type[BaseException]]] = [
    # Native complex() ValueError for text/blank; the worker maps it to #VALUE! centrally (#1577).
    ("imabs-text", "imabs", ("text",), ValueError),
    ("imabs-blank", "imabs", (None,), ValueError),
    ("imaginary-text", "imaginary", ("text",), ValueError),
    ("imaginary-blank", "imaginary", (None,), ValueError),
    ("imargument-text", "imargument", ("text",), ValueError),
    ("imargument-blank", "imargument", (None,), ValueError),
    ("imreal-text", "imreal", ("text",), ValueError),
    ("imreal-blank", "imreal", (None,), ValueError),
    ("intrate-text", "intrate", ("text", _DATE[1], 100, 105), ValueError),
    ("intrate-blank", "intrate", (None, _DATE[1], 100, 105), TypeError),
    ("intrate-basis-inf", "intrate", (_DATE[0], _DATE[1], 100, 105, _INF), OverflowError),
    ("ipmt-text", "ipmt", ("text", 1, 3, 8000), ValueError),
    ("ipmt-blank", "ipmt", (None, 1, 3, 8000), TypeError),
    ("ispmt-text", "ispmt", ("text", 1, 12, 1000), ValueError),
    ("ispmt-blank", "ispmt", (None, 1, 12, 1000), TypeError),
    ("large-inf-k", "large", ([1, 2, 3], _INF), OverflowError),
    ("loginv-text", "loginv", ("text", 0, 1), ValueError),
    ("loginv-blank", "loginv", (None, 0, 1), TypeError),
    ("lognormdist-text", "lognormdist", ("text", 0, 1), ValueError),
    ("lognormdist-blank", "lognormdist", (None, 0, 1), TypeError),
    ("lognormdist-text-flag", "lognormdist", (1, 0, 1, "abc"), ValueError),
    ("mdeterm-text", "mdeterm", ([["text", "b"], ["c", "d"]],), ValueError),
    ("mduration-text", "mduration", ("text", _DATE[1], 0.08, 0.09, 2), ValueError),
    ("mduration-blank", "mduration", (None, _DATE[1], 0.08, 0.09, 2), TypeError),
    ("mduration-basis-inf", "mduration", (_DATE[0], _DATE[1], 0.08, 0.09, 2, _INF), OverflowError),
    ("mirr-text", "mirr", (["text", 10], 0.1, 0.1), ValueError),
    ("mirr-blank", "mirr", ([None, None], 0.1, 0.1), TypeError),
    ("mround-huge", "mround", (1e308, 1e-308), OverflowError),
    ("multinomial-text", "multinomial", ("text",), ValueError),
    ("multinomial-blank", "multinomial", (None,), TypeError),
    ("multinomial-inf", "multinomial", (_INF,), OverflowError),
]


@pytest.mark.parametrize(
    "label,name,args,exc",
    _RAISES,
    ids=[row[0] for row in _RAISES],
)
def test_i_m_bad_inputs_raise(
    label: str, name: str, args: tuple[object, ...], exc: type[BaseException]
) -> None:
    with pytest.raises(exc):
        getattr(calc, name)(*args)


def test_iferror_ifna_bad_inputs() -> None:
    def _raise() -> float:
        raise ValueError("bad")

    # A non-callable is text in the value slot. The call raises TypeError,
    # which both handlers already turn into the alternate.
    assert calc.iferror("text", "#VALUE!") == "#VALUE!"  # type: ignore[arg-type]
    assert calc.ifna("text", "#VALUE!") == "#VALUE!"  # type: ignore[arg-type]
    assert calc.iferror(lambda: None, "alt") is None
    assert calc.ifna(lambda: None, "alt") is None
    assert calc.iferror(lambda: 0, "alt") == 0
    assert calc.ifna(lambda: 0, "alt") == 0
    assert calc.iferror(lambda: _INF, "alt") == _INF
    assert math.isinf(calc.ifna(lambda: _INF, "alt"))
    assert calc.iferror(_raise, "#VALUE!") == "#VALUE!"
    assert calc.ifna(_raise, "#VALUE!") == "#VALUE!"


def test_ifna_only_na() -> None:
    with np.errstate(invalid="ignore"):
        sqrt_nan = calc.ifna(lambda: np.sqrt(-1.0), 0)
    assert isinstance(sqrt_nan, (float, np.floating)) and math.isnan(sqrt_nan)
    assert calc.ifna(lambda: np.float64(calc.na()), "alt") == "alt"
    assert calc.ifna(lambda: -calc.na(), "alt") == "alt"
    assert calc.ifna(lambda: calc.textafter("abc", "z"), "alt") == "alt"
    assert calc.ifna(lambda: calc.textbefore("abc", "z"), "alt") == "alt"
    assert calc.ifna(lambda: calc.textafter("a-b", "-", 0), "alt") == "alt"
    assert calc.ifna(lambda: calc.textafter("a-b", ""), "alt") == "alt"
    assert calc.ifna(lambda: calc.prob([1, 2], [0.5], 1), "alt") == "alt"
    assert calc.ifna(lambda: calc.textjoin(",", 1, calc.na()), "alt") == "alt"
    assert calc.ifna(lambda: calc.rank(calc.na(), [1]), "alt") == "alt"
    # #N/A from xmatch reaches index as NA_NAN and returns alt; IndexError is not swallowed.
    assert calc.ifna(lambda: calc.index([1, 2], calc.xmatch(99, [1, 2], 0)), "alt") == "alt"
    with pytest.raises(IndexError):
        calc.ifna(lambda: [1][5], "alt")
    assert calc.ifna(lambda: int(float("inf")), "alt") == "alt"
    assert calc.ifna(lambda: int(None), "alt") == "alt"  # type: ignore[arg-type]
    with pytest.raises(ZeroDivisionError):
        calc.ifna(lambda: 1 / 0, "alt")

    def _raise_name() -> None:
        raise NameError("x")

    with pytest.raises(NameError):
        calc.ifna(_raise_name, "alt")


def test_error_predicates_i_m():
    # Bug Z7: iserror, iserr, istext, isnumber, iferror
    assert calc.iserror(float("nan")) is True
    assert calc.iserror(np.nan) is True
    assert calc.iserror("#VALUE!") is True
    assert calc.iserror("#N/A") is True
    assert calc.iserror("#hashtag") is False
    assert calc.iserror("normal") is False

    # iserr excludes #N/A (calc.na() and "#N/A"); a plain NaN is an error.
    assert calc.iserr(float("nan")) is True
    assert calc.iserr(calc.na()) is False
    assert calc.iserr("#VALUE!") is True
    assert calc.iserr("#N/A") is False
    assert calc.iserr("#hashtag") is False

    assert calc.istext("#hashtag") is True
    assert calc.istext("#VALUE!") is False
    assert calc.istext("hello") is True
    assert calc.istext(123) is False

    assert calc.isnumber(np.int64(10)) is True
    assert calc.isnumber(np.float64(3.14)) is True
    assert calc.isnumber(True) is False
    assert calc.isnumber(np.bool_(True)) is False
    assert calc.islogical(True) is True
    assert calc.islogical(False) is True
    assert calc.islogical(np.bool_(True)) is True
    assert calc.islogical(np.bool_(False)) is True
    assert calc.islogical(1) is False
    assert calc.isnumber(10) is True

    # iferror on token strings and NaN
    assert calc.iferror(lambda: "#VALUE!", 99) == 99
    assert calc.iferror(lambda: float("nan"), 99) == 99
    assert calc.iferror(lambda: "not an error", 99) == "not an error"


def test_large_numeric_extraction():
    # Bug Z15: large ignores text, bools, and NaN
    assert calc.large([1, float("nan"), 3], 1) == 3.0
    assert calc.large([1, "5", 3], 1) == 3.0
    assert calc.large([1, True, 3], 1) == 3.0
    assert calc.large([1, "text", 3], 2) == 1.0


def test_linest_order_and_const():
    # Bug Z12: linest multi-X reverse order [mk, ..., m1, b] and const=False
    # y = 2*x1 + 3*x2 + 5
    x1 = [1, 2, 3, 4]
    x2 = [2, 1, 4, 3]
    y = [2 * a + 3 * b + 5 for a, b in zip(x1, x2)]
    # known_x as columns: [[1, 2], [2, 1], [3, 4], [4, 3]]
    known_x = list(zip(x1, x2))
    res = calc.linest(y, known_x)
    assert isinstance(res, list)
    # Excel order: [m2, m1, b] -> [3.0, 2.0, 5.0]
    assert np.allclose(res, [3.0, 2.0, 5.0], atol=1e-6)

    # const=False: y = 2*x1 + 3*x2 (b=0.0)
    y_noconst = [2 * a + 3 * b for a, b in zip(x1, x2)]
    res_noconst = calc.linest(y_noconst, known_x, const=False)
    assert isinstance(res_noconst, list)
    assert np.allclose(res_noconst, [3.0, 2.0, 0.0], atol=1e-6)


def test_mode_mixed_types():
    # Bug Z2: mode with mixed types does not coerce numbers to strings.
    # Text is not a candidate. A bool is the number 1, so it merges with 1.
    assert calc.mode([1, 1, 2, "a"]) == 1.0
    assert calc.mode(1, 2, 2) == 2.0
    assert calc.mode([1, True, True]) == 1.0
    assert calc.mode(["text", "text"]) == "#VALUE!"


def test_linest_size_before_samples():
    assert calc.linest([1, 2, 3], [1, 2]) == "Err:502"
    assert calc.linest([1, 2], [[1, 2], [3, 5]]) == "Err:504"
    fit = calc.linest([[1, 2], [3, 4]], [[1, 2], [3, 4]])
    assert isinstance(fit, list) and np.allclose(fit, [1.0, 0.0], atol=1e-9)


def test_irr_guess_minus_one_and_overflow():
    # ScIRR starts Newton at 0.1 when the guess is -1. [-1, 1] solves at 0.
    assert calc.irr([-1, 1], -1) == pytest.approx(0.0, abs=1e-6)
    with pytest.raises(OverflowError):
        calc.irr([-1, 1], 1e308)
    assert math.isnan(calc.irr([-100] + [0] * 40 + [110], 1e6))
    # abs(NPV) < 1e-7 never finishes at this scale: the residual sticks
    # just above 1e-7. ScIRR stops on the rate step, so the rate matches
    # the unscaled series. A guess of 0 within 1e-7 of zero snaps to 0.
    small = calc.irr([-100, 30, 40, 50])
    assert calc.irr([-1e9, 3e8, 4e8, 5e8]) == pytest.approx(small)
    assert calc.irr([-1, 1], 0) == 0.0


def test_loginv_bounds_and_lognormdist_nonpositive():
    assert math.isnan(calc.loginv(0, 0, 1))
    assert math.isnan(calc.loginv(1, 0, 1))
    with pytest.raises(OverflowError):
        calc.loginv(0.5, 1e308, 1)
    assert calc.loginv(0.5, 0, 1) == pytest.approx(1.0)
    # Cumulative x <= 0 is 0. The density is NaN. A huge mean does not raise.
    assert calc.lognormdist(0, 0, 1) == 0.0
    assert calc.lognormdist(-1, 0, 1) == 0.0
    assert math.isnan(calc.lognormdist(0, 0, 1, False))
    # ScLogNormDist uses integralPhi((ln x - mean) / sd), so a huge mean is 0 rather than NaN.
    assert calc.lognormdist(1, 1e308, 1) == 0.0
    assert calc.lognormdist(1, 0, 1) == pytest.approx(0.5)
    assert calc.lognormdist(1, 0, 1, False) == pytest.approx(1.0 / math.sqrt(2.0 * math.pi))


def test_im_suffix_blanks_and_nonfinite():
    assert calc.imsum("1+2j", "3+j") == "4+3j"
    # First imaginary unit wins. Mixed i then j is not #VALUE!.
    assert calc.imsum("1+2i", "3+j") == "4+3i"
    assert calc.imsum([None, "1+i", ""]) == "1+i"
    assert calc.improduct([None, "2+j"]) == "2+j"
    assert calc.improduct("j") == "j"
    assert calc.imargument(0) is not None and math.isnan(calc.imargument(0))
    assert math.isnan(calc.imargument("0+0i"))
    assert calc.improduct("1e308", "1e308") == "#VALUE!"
    assert calc.imsum("nan") == "#VALUE!"


def test_isnontext_matches_istext():
    assert calc.isnontext("#hashtag") is False
    assert calc.isnontext("") is False
    assert calc.istext("#hashtag") is True
    assert calc.istext("") is True
    assert calc.isnontext("#VALUE!") is True
    assert calc.isnontext(None) is True


def test_lookup_rejects_cross_type_and_miss_is_na():
    assert calc.lookup(20, ["10x"]) == "#N/A"
    assert calc.lookup("text", [1, 2, 3]) == "#N/A"
    assert calc.lookup("b", ["a", "b", "c"]) == "b"
    assert calc.lookup(2, [1, 2, 3]) == 2


def test_linest_const_text_and_blank_known_x():
    y = [6, 7, 8]
    x = [1, 2, 3]
    # "0" and "FALSE" coerce to falsy, forcing the intercept to 0.0.
    assert np.allclose(calc.linest(y, x, "0"), [3.1428571428571423, 0.0], atol=1e-9)
    assert np.allclose(calc.linest(y, x, "FALSE"), [3.1428571428571423, 0.0], atol=1e-9)
    assert np.allclose(calc.linest(y, x, "TRUE"), [1.0, 5.0], atol=1e-9)
    # Same const coercion on LOGEST. "FALSE" forces the multiplicative intercept to 1.
    through_origin = calc.logest([1, 2, 4], x, "FALSE")
    assert isinstance(through_origin, list)
    assert through_origin[-1] == pytest.approx(1.0)
    # A present blank known_x is not the omitted argument.
    assert calc.linest(y, None) == "Err:502"
    omitted = calc.linest([1, 2, 3])
    assert isinstance(omitted, list)
    assert np.allclose(omitted, [1.0, 0.0], atol=1e-9)


def test_mround_zero_and_negative_multiple_is_positive_zero():
    result = calc.mround(0, -1)
    assert result == 0.0
    assert math.copysign(1.0, result) == 1.0


def test_intercept_drops_text_pairs():
    # slope keeps (1, 1) and (5, 3); parsing the inputs with dtype=float would raise on the text.
    assert calc.intercept([1.0, "text", 5.0], [1.0, 2.0, 3.0]) == pytest.approx(-1.0)


def test_jis_integral_float_has_no_decimal():
    assert calc.jis(1.0) == "１"
    assert calc.jis(1.5) == "１．５"
    assert calc.jis(None) == ""
    assert calc.jis("abc 1") == "ａｂｃ\u3000１"
    assert calc.jis("ｶ") == "カ"


def test_ipmt_any_nonzero_type_is_beginning():
    # GetBool() is GetDouble() != 0, so any non-zero type means beginning-of-period.
    beginning = calc.ipmt(0.1, 1, 3, 8000, 0, 1)
    assert beginning == 0.0
    assert calc.ipmt(0.1, 1, 3, 8000, 0, 2) == beginning
    assert calc.ipmt(0.1, 1, 3, 8000, 0, -1) == beginning
    assert calc.ipmt(0.1, 1, 3, 8000, 0, 0.5) == beginning
    assert calc.ipmt(0.1, 1, 3, 8000, 0, 0) == pytest.approx(-800.0)
    assert math.isnan(calc.ipmt(0.1, 1, 3, 8000, 0, float("inf")))
    assert nan_error_code(calc.ipmt(0.1, 0, 3, 8000)) == 502
    assert nan_error_code(calc.ipmt(0.1, 3.5, 3, 8000)) == 502


def test_lookup_two_dimensional_uses_first_and_last():
    table = [[1, 10], [2, 20], [3, 30]]
    assert calc.lookup(2, table) == 20
    assert calc.lookup(2, table, [100, 200, 300]) == 200
    # More columns than rows: search the first row, return the last row.
    assert calc.lookup(2, [[1, 2, 3], [10, 20, 30]]) == 20
    assert calc.lookup(2, [1, 2, 3], [10, 20, 30]) == 20
    assert calc.lookup(2, table, [[100, 200], [300, 400]]) == "#VALUE!"


def test_matrix_scalar_and_flat_list():
    assert calc.mdeterm(5) == pytest.approx(5.0)
    assert calc.mdeterm([5]) == pytest.approx(5.0)
    with pytest.raises(np.linalg.LinAlgError):
        calc.mdeterm([1, 2, 3])
    assert calc.mmult([1, 2], [3, 4]) == "#VALUE!"
    assert calc.mmult([[1, 2]], [[3], [4]]) == [[11.0]]
    assert calc.mtrans([1, 2, 3]) == [[1], [2], [3]]
    assert calc.mtrans(0) == 0
    assert calc.minverse(5) == [[0.2]]
    # Singular stays #VALUE!. Calc's code is Err:502, not #NUM!.
    assert calc.minverse([[1, 2], [2, 4]]) == "#VALUE!"


def test_munit_zero_and_cap():
    assert calc.munit(0) == "#VALUE!"
    assert calc.munit(0.9) == "#VALUE!"
    assert isinstance(calc.munit(1024), list)
    assert calc.munit(1025) == "#VALUE!"
    assert calc.munit(2.9) == [[1.0, 0.0], [0.0, 1.0]]


def test_multinomial_bounds_float_range():
    # comb(2e9, 1e9) must not run. A sum cap would reject the finite cases below.
    assert math.isnan(calc.multinomial(1e9, 1e9))
    assert calc.multinomial(1e6, 1) == 1000001.0
    assert calc.multinomial(1e308) == 1.0
    assert calc.multinomial(1e308, 1) == 1e308
    assert calc.multinomial(2, 3, 4) == 1260.0
    assert math.isfinite(calc.multinomial(500, 500))
    assert math.isnan(calc.multinomial(600, 600))
    # Each C(600, 100), C(500, 100), ... fits; the product does not.
    assert math.isnan(calc.multinomial(*([100] * 6)))


def test_ispmt_and_mirr_huge_int_overflows():
    huge = 10**10000
    with pytest.raises(OverflowError):
        calc.ispmt(huge, 1, 12, 100)
    with pytest.raises(OverflowError):
        calc.mirr([-100, 10], huge, 0.1)


def test_iseven_bool_is_numeric_and_mround_half_ulp():
    # Calc stores TRUE as 1. Excel's #VALUE! for a boolean is not copied.
    assert calc.iseven(True) is False
    assert calc.isodd(True) is True
    # floor(q + 0.5) is 1 here, and getMround's approxValue path is also 1.
    assert calc.mround(math.nextafter(0.5, 0.0), 1) == 1.0


def test_isoweeknum_date_matches_serial():
    day = dt.date(2023, 1, 1)
    assert calc.isoweeknum(day) == calc.isoweeknum(day.toordinal() - 693594)


def test_linest_scalar_through_origin():
    assert np.allclose(calc.linest(5, 3, False), [5 / 3, 0.0])
    assert np.allclose(calc.logest(5, 3, 0), [1.7099759466766968, 1.0])


def test_index_and_ifna_sandbox_interpreter_error():
    table = CalcRange([[1, 2], [3, 4], [5, 6]])
    assert calc.index(table, 2, 1) == 3
    assert calc.index(table, CalcRange([[2]]), CalcRange([[1]])) == 3
    assert calc.index(table, 9, 1) == "#REF!"
    assert calc.index(table, -1, 1) == "Err:502"
    assert calc.index(table, 0, 2) == [[2], [4], [6]]
    assert calc.index(table, 2, 0) == [[3, 4]]
    assert calc.index([[10, 20, 30]], 2) == 20
    assert calc.index(table, "#N/A", "#DIV/0!") == "#DIV/0!"
    assert calc.index([[1, "#DIV/0!"], [3, 4]], 1, 1) == 1
    assert math.isnan(calc.index([1, 2], float("nan")))
    assert math.isnan(calc.index([1, 2], np.float64("nan")))
    assert calc.ifna(lambda: calc.index([1, 2], 9), "x") == "#REF!"

    executor = CompiledPythonExecutor(additional_authorized_imports=[])
    executor.send_variables({"calc": calc})
    with pytest.raises(InterpreterError):
        executor("calc.ifna(lambda: getattr(1, '__cl' + 'ass__'), 'alt')")
    with pytest.raises(InterpreterError):
        executor("calc.iferror(lambda: getattr(1, '__cl' + 'ass__'), 'alt')")


def test_is_predicates_and_iferror_unwrap_calc_range():
    assert calc.isblank(CalcRange([[None]])) is True
    assert calc.isblank(CalcRange([[""]])) is False
    assert calc.isblank(CalcRange([[" "]])) is False
    assert calc.isblank(CalcRange([[0]])) is False
    assert calc.iserror(CalcRange([[float("nan")]])) is True
    assert calc.iserror(CalcRange([["#VALUE!"]])) is True
    assert calc.iserror(CalcRange([[1]])) is False
    assert calc.iserr(CalcRange([["#VALUE!"]])) is True
    assert calc.iserr(CalcRange([["#N/A"]])) is False
    assert calc.isna(CalcRange([["#N/A"]])) is True
    assert calc.isna(CalcRange([[calc.na()]])) is True
    assert calc.isna(CalcRange([[1]])) is False
    assert calc.islogical(CalcRange([[True]])) is True
    assert calc.islogical(CalcRange([[1]])) is False
    assert calc.isnumber(CalcRange([[42]])) is True
    assert calc.isnumber(CalcRange([[True]])) is False
    assert calc.istext(CalcRange([["hello"]])) is True
    assert calc.istext(CalcRange([["#VALUE!"]])) is False
    assert calc.isnontext(CalcRange([[42]])) is True
    assert calc.isnontext(CalcRange([["hello"]])) is False
    assert calc.iseven(CalcRange([[4]])) is True
    assert calc.isodd(CalcRange([[3]])) is True
    assert calc.iferror(lambda: CalcRange([["#VALUE!"]]), 99) == 99
    assert calc.iferror(lambda: CalcRange([[float("nan")]]), 99) == 99
    assert calc.iferror(lambda: CalcRange([[7]]), 99) == 7
    assert math.isnan(calc.iferror(lambda: CalcRange([[None]]), 0) + 1)
    assert calc.ifna(lambda: CalcRange([["#N/A"]]), 99) == 99
    assert calc.ifna(lambda: CalcRange([[7]]), 99) == 7
    assert math.isnan(calc.ifna(lambda: CalcRange([[None]]), 0) + 1)
    assert calc.left("abcdef", None) == ""
    assert nan_error_code(calc.mid("abcdef", None, 2)) == 502
    # Multi-cell CalcRange is not a scalar match and does not raise.
    multi = CalcRange([[1, 2], [3, 4]])
    assert calc.isblank(multi) is False
    assert calc.isnumber(multi) is False
    assert calc.istext(multi) is False
    assert calc.isnontext(multi) is True


def test_regression_and_lookup_error_codes():
    assert calc.linest([1, "#DIV/0!", 3], [1, 2, 3]) == "#DIV/0!"
    assert calc.linest([1, "#DIV/0!", 3], [1, "#N/A", 3]) == "#N/A"
    res = calc.logest([1, DIV0_NAN, 4], [1, 2, 3])
    assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 532
    assert calc.linest([[1], [2], [3]], [[1, 2, 3], [4, 5, 6]]) == "Err:502"
    assert calc.linest([[1, 2, 3]], [[1], [2], [3]]) == "Err:502"
    assert calc.linest([[1], [2], [3]], [[1, 2, 3]]) == "Err:502"
    assert calc.linest([[1, 2], [3, 4]], [[1], [2], [3], [4]]) == "Err:502"
    assert calc.linest([[1, 2], [3, 4]], [[1, 2], [3, 4]]) == pytest.approx([1.0, 0.0])
    assert calc.linest([1, 2, 3], [7, 7, 7]) == "#VALUE!"
    assert calc.linest([1, 2, 3], [0, 0, 0], False) == "#VALUE!"
    assert calc.lookup("#DIV/0!", [1, 2, 3]) == "#DIV/0!"
    assert calc.lookup(CalcRange([[2]]), [1, 2, 3]) == 2


def test_matrix_helpers_reject_empty_stack():
    empty = np.zeros((0, 2, 2))
    assert calc.minverse(empty) == "#VALUE!"
    assert calc.mmult(empty, [[1]]) == "#VALUE!"
    assert calc.mtrans(empty) == "#VALUE!"


def test_kurt_mdeterm_linest_do_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        assert math.isnan(calc.kurt(1e308, 1e308, -1e308, 5))
        assert math.isinf(calc.mdeterm([[1e200, 0], [0, 1e200]]))
        assert len(calc.linest([1, 2, 3], [1e308, -1e308, 1e308])) == 2


def test_lcm():
    assert calc.lcm(12.5, 5) == 60.0
    assert calc.lcm(4.9, 6.9) == 12.0
    assert calc.lcm([None, "hi"]) == 1.0
    assert calc.lcm(None, 4) == 0.0
    assert calc.lcm(CalcRange([[None]]), 4) == 0.0
    assert math.isnan(calc.lcm((2**52 + 1) * 2**971, (2**52 + 3) * 2**971))
    assert nan_error_code(calc.lcm(-4, 6)) == 502


def test_left_and_mid():
    assert calc.left(111.0, 5) == "111"
    assert calc.left("abc", 2147483647.5) == "abc"
    assert nan_error_code(calc.left("abc", -1)) == 502
    assert calc.mid(111.0, 2, 2) == "11"
    assert calc.mid("abc", 1, 2147483647.5) == "abc"
    assert nan_error_code(calc.mid("abc", 0, 1)) == 502
    assert nan_error_code(calc.mid("abc", 1, -1)) == 502


def test_jis_multicell_range_raises():
    with pytest.raises(TypeError):
        calc.jis(CalcRange([["a"], ["b"]]))


def test_maxifs_minifs():
    vals = [10.0, 25.0, 5.0, 40.0, "text"]
    cats = ["A", "B", "A", "B", "A"]
    flags = [1, 1, 2, 2, 1]

    assert calc.maxifs(vals, cats, "A") == 10.0
    assert calc.maxifs(vals, cats, "B", flags, ">1") == 40.0
    assert calc.minifs(vals, cats, "B") == 25.0
    assert calc.minifs(vals, cats, "A", flags, "<2") == 10.0
    # CalcRange is what =PY() passes in real use
    assert calc.maxifs(CalcRange([[10.0, None], [-3.0, 25.0]]), CalcRange([["A", "A"], ["B", "B"]]), "B") == 25.0
    # All-negative matches must not fall back to 0.0; blanks (None and plain NaN from 100+ cell ranges) are skipped (IterateParametersIfs)
    assert calc.maxifs([-5, -3, -9], ["x"] * 3, "x") == -3.0
    assert calc.minifs([-5, -3, -9], ["x"] * 3, "x") == -9.0
    assert calc.maxifs([None, -3.0], ["x", "x"], "x") == -3.0
    assert calc.maxifs([float("nan"), -3.0], ["x", "x"], "x") == -3.0
    assert calc.minifs([float("nan"), -3.0], ["x", "x"], "x") == -3.0
    # TRUE is a numeric cell in Calc (hasNumeric), so it counts as 1
    assert calc.maxifs([True, 0.5], ["x", "x"], "x") == 1.0
    # No matching numeric cells returns 0.0 (ScMaxIfs_MS / ScMinIfs_MS)
    assert calc.maxifs(vals, cats, "Z") == 0.0
    assert calc.minifs(vals, cats, "Z") == 0.0
    assert calc.maxifs(["only_text"], ["A"], "A") == 0.0
    # Shape mismatch, odd args, or no criteria pairs returns #VALUE!
    assert calc.maxifs([1, 2], [1, 2, 3], ">0") == "#VALUE!"
    assert calc.minifs([1, 2], [1, 2]) == "#VALUE!"
    assert calc.maxifs([1, 2]) == "#VALUE!"
    # Errors propagate (including coded Err NaNs)
    assert calc.maxifs([10.0, "#DIV/0!"], ["A", "A"], "A") == "#DIV/0!"
    assert calc.maxifs([1.0], [1.0], CalcRange([["#N/A"]])) == "#N/A"
    err_nan = calc.maxifs([1.0, DIV0_NAN], ["x", "x"], "x")
    assert isinstance(err_nan, float) and nan_error_code(err_nan) == 532
def test_matches_mask():
    assert calc.matches(15, ">10") is True
    assert calc.matches(5, ">10") is False
    assert calc.matches("apple", "ap*") is True
    assert calc.matches(None, "") is True
    assert calc.matches(5, "#DIV/0!") is False  # string error token is text criterion
    assert calc.matches("#N/A", "#N/A") is True
    assert calc.matches(CalcRange([[15]]), ">10") is True
    assert math.isnan(calc.matches(1, float("nan")))
    assert calc.matches(1, CalcRange([["#N/A"]])) == "#N/A"
    assert nan_error_code(calc.matches([1, 2], ">0")) == 519
    assert nan_error_code(calc.matches(CalcRange([[1], [2]]), ">0")) == 519
    assert nan_error_code(calc.matches(5, CalcRange([[1], [2]]))) == 519

    m = calc.mask([[1, 12], [20, "x"]], ">10")
    assert isinstance(m, np.ndarray) and m.shape == (2, 2)
    assert m.tolist() == [[False, True], [True, False]]
    assert calc.mask([["#DIV/0!", 12]], ">10").tolist() == [[False, True]]
    assert nan_error_code(calc.mask([1, 2], CalcRange([[1], [2]]))) == 519
    sales = pd.Series([5, 15, 20], name="Sales")
    assert sales[calc.mask(sales, ">10")].tolist() == [15, 20]


def test_logical_passes_bools_and_raises_on_error_values():
    assert calc.logical(True) is True
    assert calc.logical(np.bool_(False)) is False
    assert calc.logical(CalcRange([[True]])) is True
    from plugin.scripting.venv.calc_functions_util import DIV0_NAN, NA_NAN, CalcErrorValue

    # The raised error keeps Calc's code so the cell shows the same error.
    cases = [("#VALUE!", "#VALUE!"), (" #N/A ", "#N/A"), (float("nan"), "#NUM!"), (DIV0_NAN, "#DIV/0!"), (NA_NAN, "#N/A")]
    for err, token in cases:
        with pytest.raises(CalcErrorValue) as excinfo:
            calc.logical(err)
        assert excinfo.value.token == token
        assert str(excinfo.value) == token


def test_ifna_catches_only_na_from_logical():
    from plugin.scripting.venv.calc_functions_util import DIV0_NAN, NA_NAN, CalcErrorValue

    assert calc.ifna(lambda: calc.logical(NA_NAN), 7) == 7
    with pytest.raises(CalcErrorValue):
        calc.ifna(lambda: calc.logical(DIV0_NAN), 7)
    assert calc.iferror(lambda: calc.logical(DIV0_NAN), 7) == 7


def test_min_max_or_zero_with_no_numbers():
    assert calc.min_or_zero(calc.numbers(CalcRange([[None, "x"]]))) == 0.0
    assert calc.max_or_zero(calc.numbers(CalcRange([[None, "x"]]))) == 0.0
    assert calc.min_or_zero(calc.numbers(CalcRange([[3.0, None, -2.0]]))) == -2.0
    assert calc.max_or_zero(calc.numbers(CalcRange([[3.0, "note", -2.0]]))) == 3.0


def test_mirr_propagates_errors():
    val_err = calc.mirr([1, -1, VALUE_NAN], 0.1, 0.1)
    assert isinstance(val_err, float) and math.isnan(val_err) and nan_error_code(val_err) == 519
    assert calc.mirr([1, -1, "#DIV/0!"], 0.1, 0.1) == "#DIV/0!"
    rate_err = calc.mirr([1, -1], NA_NAN, 0.1)
    assert isinstance(rate_err, float) and math.isnan(rate_err) and nan_error_code(rate_err) == 0x7FFF
    assert calc.mirr([1, -1], 0.1, "#N/A") == "#N/A"


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        # Values from LibreOffice 26.8: each part has 15 significant digits (%.15g).
        (lambda: calc.imcos("1+j"), "0.833730025131149-0.988897705762865j"),
        (lambda: calc.imdiv("1-j", "3-j"), "0.4-0.2j"),
        (lambda: calc.imexp("9-2j"), "-3372.07274273649-7368.11336469684j"),
        (lambda: calc.imlog10("3-j"), "0.5-0.139734490323774j"),
        (lambda: calc.impower("8-2j", 9.2), "-169691027.479611-208555947.133373j"),
        (lambda: calc.imsqrt("1+j"), "1.09868411346781+0.455089860562227j"),
        # IMPOWER goes through log and polar form like libstdc++'s std::pow.
        (lambda: calc.impower("2+3i", 3), "-46+9.00000000000001i"),
        (lambda: calc.impower("i", 2), "-1+1.22464679914735e-16i"),
        (lambda: calc.impower("3", 2), "9"),
        (lambda: calc.complex(123456789012345678, 1), "1.23456789012346e+17+i"),
        # A unit imaginary part is the unit alone.
        (lambda: calc.imconjugate("3-i"), "3+i"),
        (lambda: calc.imconjugate("-j"), "j"),
        (lambda: calc.imconjugate("2.5i"), "-2.5i"),
    ],
)
def test_complex_text_has_fifteen_digits(call, expected):
    assert call() == expected


@pytest.mark.parametrize("empty", [None, float("nan")])
def test_lookup_of_an_empty_cell_is_zero_and_empty_text(empty):
    # An empty cell arrives as None, or as NaN in a numeric range of 100 or more cells.
    keys = CalcRange([[1.0], [2.0], [3.0]])
    values = CalcRange([[10.0], [empty], [30.0]])
    table = CalcRange([[1.0, 10.0], [2.0, empty], [3.0, 30.0]])
    row = CalcRange([[1.0, 2.0], [10.0, empty]])
    found = [calc.index(values, 2), calc.xlookup(2, keys, values), calc.vlookup(2, table, 2, False), calc.lookup(2, keys, values), calc.hlookup(2, row, 2, False)]
    for cell in found:
        assert cell + 1 == 1
        assert not cell
        assert calc.isblank(cell) and not calc.isnumber(cell) and not calc.iserror(cell)
        assert calc.compare(cell, "=", "") and calc.compare(cell, "=", 0)
        assert calc.py_str(cell) == ""
        assert calc.round_(calc.num(cell), 2) == 0
    # Calc shows 0 for INDEX and XLOOKUP, and an empty cell for the others.
    assert [to_wire(cell) for cell in found] == [0.0, 0.0, "", "", ""]
    assert calc.sum_(calc.index(values, 0, 1)) == 40
    # The one cell of a one-cell range: NaN is an error there.
    assert calc.iserror(calc.index(CalcRange([[float("nan")]]), 1))


def test_lookup_of_an_error_in_a_computed_array_stays_an_error():
    # LibreOffice 26.8: =INDEX(SQRT(A1:A2);1) with -1 in A1 is Err:502, and a NaN in a one-cell range is an error too.
    nan = float("nan")
    computed = np.array([[nan], [2.0]])
    found = [
        calc.index(computed, 1),
        calc.index(computed, 0)[0][0],
        calc.lookup(1, CalcRange([[1], [2]]), computed),
        calc.vlookup(1, np.array([[1.0, nan], [2.0, 5.0]]), 2, 0),
        calc.xlookup(1, CalcRange([[1], [2]]), computed),
        calc.xlookup(1, CalcRange([[1]]), CalcRange([[nan]])),
    ]
    assert all(isinstance(value, float) and math.isnan(value) for value in found), found


def test_average_of_an_empty_cell_a_lookup_found():
    # LibreOffice 26.8: AVERAGE skips the empty cell of INDEX, a reference, and counts the one of VLOOKUP as 0.
    cells = CalcRange([[1, None], [2, 5]])
    assert calc.numbers(calc.index(cells, 1, 2)).tolist() == []
    assert calc.numbers(calc.vlookup(1, cells, 2, 0)).tolist() == [0.0]
    assert [calc.count(calc.index(cells, 1, 2)), calc.count(calc.vlookup(1, cells, 2, 0))] == [0, 1]
    assert [calc.counta(calc.index(cells, 1, 2)), calc.counta(calc.vlookup(1, cells, 2, 0))] == [0, 1]


def _empty_from_a_lookup() -> dict[str, object]:
    """The empty cell B2 as each lookup gives it: =INDEX(B1:B3;2) and =VLOOKUP(2;A1:B3;2;0)."""
    table = CalcRange([[1.0, 10.0], [2.0, None], [3.0, 30.0]])
    return {"index": calc.index(CalcRange([[10.0], [None], [30.0]]), 2), "vlookup": calc.vlookup(2, table, 2, False)}


@pytest.mark.parametrize("found", ["index", "vlookup"])
def test_the_empty_cell_a_lookup_found_is_zero_as_a_number_argument(found):
    # LibreOffice 26.2, with 0 for the empty cell in each.
    empty = _empty_from_a_lookup()[found]
    assert calc.pmt(0.01, 12, 1000, empty) == pytest.approx(-88.8487886783417)
    assert calc.pmt(empty, 12, 1000) == pytest.approx(-83.3333333333333)
    assert calc.nper(0.01, -100, 1000, empty) == pytest.approx(10.5886444594232)
    assert calc.npv(empty, 100, 100) == 200


@pytest.mark.parametrize("found", ["index", "vlookup"])
def test_the_empty_cell_a_lookup_found_is_zero_as_a_criterion(found):
    # LibreOffice 26.2: COUNTIF(C1:C5;INDEX(...)) counts the 0 and not the empty cells.
    empty = _empty_from_a_lookup()[found]
    cells, amounts = CalcRange([[None], [0.0], [None], [7.0], [None]]), CalcRange([[1.0], [2.0], [3.0], [4.0], [5.0]])
    assert calc.countif(cells, empty) == 1
    assert calc.countifs(cells, empty) == 1
    assert calc.sumif(cells, empty, amounts) == 2
    assert calc.averageif(cells, empty, amounts) == 2


def test_the_empty_cell_that_vlookup_found_is_the_value_zero():
    # LibreOffice 26.2: VLOOKUP gives a value, so MATCH finds a 0, NPV has a period for it and ISEVEN is TRUE.
    # XMATCH uses GetRawStackType and does not match 0. INDEX gives a reference, which finds nothing and is skipped by NPV.
    empty = _empty_from_a_lookup()
    cells = CalcRange([[5.0, 50.0], [0.0, 60.0]])
    keys = CalcRange([[5.0], [0.0]])
    assert calc.match(empty["vlookup"], keys, 0) == 2
    assert calc.isna(calc.xmatch(empty["vlookup"], keys, 0))
    assert calc.vlookup(empty["vlookup"], cells, 2, 0) == 60
    assert calc.lookup(empty["vlookup"], CalcRange([[0.0], [5.0]]), CalcRange([[60.0], [50.0]])) == 60
    assert calc.npv(0.1, empty["vlookup"], 100) == pytest.approx(82.6446280991735)
    assert calc.iseven(empty["vlookup"]) is True
    assert calc.isna(calc.match(empty["index"], keys, 0))
    assert calc.isna(calc.xmatch(empty["index"], keys, 0))
    assert calc.isna(calc.lookup(empty["index"], CalcRange([[0.0], [5.0]]), CalcRange([[60.0], [50.0]])))
    assert calc.npv(0.1, empty["index"], 100) == pytest.approx(90.9090909090909)


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        pytest.param(CalcRange([[None]]), True, id="blank_cell"),
        pytest.param(CalcRange([[""]]), True, id="empty_string_cell"),
        pytest.param(None, True, id="none_scalar"),
        pytest.param("", True, id="empty_string_scalar"),
        pytest.param(0, False, id="zero"),
        pytest.param(CalcRange([["#N/A"]]), False, id="error_spelled_cell_text"),
    ],
)
def test_is_empty_is_a_cell_compared_with_empty_text(cell, expected):
    assert calc.is_empty(cell) is expected


def test_join_writes_each_part_as_calc_does():
    assert calc.join() == ""
    assert calc.join("a", CalcRange([[None]]), "b") == "ab"
    assert calc.join(1.0, "-", True) == "1-TRUE"
    assert calc.join(CalcRange([["#N/A"]]), CalcRange([[None]]), "x") == "#N/Ax"
    assert calc.join(calc.literal_text("#N/A"), "x") == "#N/Ax"
    with pytest.raises(CalcErrorValue):
        calc.join("#N/A", "x")
    with pytest.raises(CalcErrorValue):
        calc.join("#N/A", lambda: 1 / 0)
    with pytest.raises(CalcErrorValue):
        calc.join(DIV0_NAN, "x")
