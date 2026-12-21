"""AVERAGEA, MAXA, MINA and the other *A functions read a referenced cell as Calc does: its text
counts as 0, even "1.1", and an empty cell is skipped. Expected values are from LibreOffice 26.8.

In =PY() the text TRUE in a cell arrives as a logical and a TRUE() cell as the number 1, so a
logical inside a reference is text.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.scripting.calc_range import CalcRange

TEXT_NUMBERS = CalcRange([["1"], ["1.1"], ["3"]])


def run(formula: str, data=None):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    return eval(res.code, {"calc": calc, "np": np, "math": math, "data": data})


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        ("=MINA(B4:B6)", TEXT_NUMBERS, 0.0),
        ("=MAXA(B4:B6;C1;G9)", [TEXT_NUMBERS, CalcRange([[-2.99999]]), CalcRange([[2.3456]])], 2.3456),
        ("=VARA(B4:B6)", TEXT_NUMBERS, 0.0),
        # B1 holds the text TRUE, which arrives as a logical: it is text, so 0.
        ("=AVERAGEA(B1;2)", CalcRange([[True]]), 1.0),
        # B2 holds =TRUE(), which arrives as 1.
        ("=AVERAGEA(B2;2)", CalcRange([[1.0]]), 1.5),
        ("=AVERAGEA(TRUE();2)", None, 1.5),
        # An empty single cell is skipped, not a 0.
        ("=MINA(B8;5)", CalcRange([[None]]), 5.0),
        ("=MAXA(B8)", CalcRange([[None]]), 0.0),
    ],
)
def test_a_functions_match_calc(formula, data, expected):
    assert run(formula, data) == pytest.approx(expected)


@pytest.mark.parametrize(
    "formula",
    [
        # Direct text follows the document's text conversion setting: MINA("-23";5) is 0 in a new
        # document and -23 in one that converts text.
        '=MINA("-23";5)',
        '=AVERAGEA("1";1;A16)',
        # Which cells hold a logical cannot be told apart from text TRUE and from 1.
        "=ISLOGICAL(B16)",
    ],
)
def test_shapes_that_stay_native(formula):
    assert not translate_formula(formula, "Z1").ok
