"""IFERROR, IFNA and CHOOSE evaluate only the argument they return, as Calc does
(ScIfError and ScChooseJump jump past the other arguments). Expected values are from
LibreOffice 26.8.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula


def run(formula: str):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    return eval(res.code, {"calc": calc, "np": np, "math": math})


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        # The fallback or option that is not returned never runs.
        ("=IFERROR(5;1/0)", 5),
        ("=IFNA(5;1/0)", 5),
        ("=CHOOSE(1;2;1/0)", 2),
        ("=SUM(CHOOSE(1;2;1/0))", 2.0),
        ('=CHOOSE(1;"a";VALUE("x"))', "a"),
        # The fallback runs when it is used.
        ("=IFNA(NA();SQRT(4))", 2.0),
        ('=CHOOSE(2;"a";UPPER("b"))', "B"),
    ],
)
def test_unused_arguments_are_not_evaluated(formula, expected):
    assert run(formula) == expected


@pytest.mark.parametrize("formula", ["=IFERROR(1/0;1/0)", "=CHOOSE(2;2;1/0)"])
def test_a_returned_argument_keeps_its_error(formula):
    # Calc shows #DIV/0!; the =PY() worker turns the ZeroDivisionError into that error.
    with pytest.raises(ZeroDivisionError):
        run(formula)


def test_ifna_keeps_a_non_na_error_and_skips_the_fallback():
    # IFNA(1/0;LN(0)) is #DIV/0! in Calc: the first argument's error is not #N/A.
    with pytest.raises(ZeroDivisionError):
        run("=IFNA(1/0;LN(0))")


def test_only_computed_arguments_become_functions():
    # A literal or a reference cannot raise, so it stays as it is and the code stays short.
    assert translate_formula('=IFERROR(A1/B1;"")', "Z1").code.endswith(", '')")
    assert translate_formula("=CHOOSE(2;A1;B1*2)", "Z1").code == "calc.choose(2, data[0], lambda: (data[1] * 2))"
