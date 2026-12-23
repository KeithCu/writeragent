# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Layout of converted =PY() code: no redundant parentheses, long code broken at IF branches."""

from __future__ import annotations

import ast
import time

import pytest

from plugin.calc.spreadsheet_import.pretty import LINE_WIDTH, readable_code
from plugin.calc.spreadsheet_import.translate import translate_formula

# Converted from real workbooks in the converter test set.
_IFS = "=IFS(L2=\"Apple\";\"Fruit\";L2=\"Potato\";\"Veg\";L2=\"Steak\";\"Meat\";1;\"Misc\")"  # lo-logical-ifs.fods A8
_GROWTH = "=N28*(1+IF(O$8<=5;$E28;$E28+(TGR-$E28)*(O$8-5)/5))"  # swiss-dcf-example.xlsx Reverse DCF O28
_DCF = (  # swiss-dcf-example.xlsx Reverse DCF F97
    "=IF(Inputs_OK=1;(SUMPRODUCT(FCF_Used;In_Forecast;1/(1+$E97)^Disc_Period)+IF(Exit_Flag=1;"
    "EBITDA_N*Exit_Multiple/(1+$E97)^Forecast_Years;IF(TGR<$E97;FCF_N*(1+TGR)/($E97-TGR)/"
    "(1+$E97)^(Forecast_Years-Mid_Year);0))+Net_Bridge)/Shares;0)"
)


def _code(formula: str, cell: str = "Z1") -> str:
    res = translate_formula(formula, cell)
    assert res.ok
    return res.code


def test_redundant_parentheses_go():
    assert readable_code("((data[0] + data[1]) * 2)") == "(data[0] + data[1]) * 2"
    assert readable_code("(data[0] - (data[1] - data[2]))") == "data[0] - (data[1] - data[2])"
    assert readable_code("((data[0] ** 2) ** 3)") == "(data[0] ** 2) ** 3"
    assert readable_code("(1 if (data[0] > 2) else 0)") == "1 if data[0] > 2 else 0"


def test_if_chain_has_one_branch_per_line():
    assert readable_code(_code(_IFS)) == (
        "(\n"
        "    'Fruit' if calc.eq(data, 'Apple')\n"
        "    else 'Veg' if calc.eq(data, 'Potato')\n"
        "    else 'Meat' if calc.eq(data, 'Steak')\n"
        "    else 'Misc' if 1\n"
        "    else calc.na()\n"
        ")"
    )


def test_short_start_stays_on_the_line_of_a_long_if():
    assert readable_code(_code(_GROWTH)) == (
        "data[0] * (1 + (\n"
        "    data[2] if data[1] <= 5\n"
        "    else data[2] + (calc.arith_cells(data[3]) - data[2]) * (data[1] - 5) / 5\n"
        "))"
    )


@pytest.mark.parametrize("formula", [_IFS, _GROWTH, _DCF, "=SUMPRODUCT((A1:A3>0)*ROW(A1:A3))", "=-(-(A1))^2"])
def test_layout_is_the_same_python(formula):
    code = _code(formula)
    text = readable_code(code)
    assert ast.dump(ast.parse(text, mode="eval")) == ast.dump(ast.parse(code, mode="eval"))
    assert all(len(line) <= LINE_WIDTH for line in text.splitlines())


def test_code_too_long_to_break_stays_on_one_line():
    code = _code(_DCF)
    text = readable_code(code, max_chars=len(code) - 1)
    assert "\n" not in text and len(text) < len(code)


def test_code_that_is_not_one_expression_is_kept():
    assert readable_code("x = 1") == "x = 1"


def test_deep_nesting_is_laid_out_quickly():
    # Each level used to be laid out twice: 12 levels took 44 seconds, 30 would not finish.
    code = "(" * 60 + "data[0]" + "".join(f" * data[1]) + {i}.25)" for i in range(30))
    started = time.perf_counter()
    assert "\n" in readable_code(code)
    assert time.perf_counter() - started < 5


def test_a_long_and_or_has_one_test_per_line():
    and_formula = '=IF(AND(A1>0;B1<5;C1>=100;D1<>"";E1>0;F1<5;G1<10);1;0)'
    assert readable_code(_code(and_formula)) == (
        "(\n"
        "    1 if (\n"
        "        data[0] > 0\n"
        "        and data[1] < 5\n"
        "        and data[2] >= 100\n"
        "        and not calc.is_empty(data[3])\n"
        "        and data[4] > 0\n"
        "        and data[5] < 5\n"
        "        and data[6] < 10\n"
        "    )\n"
        "    else 0\n"
        ")"
    )
    or_formula = '=OR(A1>0;B1<5;C1>=100;D1="";E1>0;F1<5;G1<10;H1<>0)'
    assert readable_code(_code(or_formula)) == (
        "(\n"
        "    data[0] > 0\n"
        "    or data[1] < 5\n"
        "    or data[2] >= 100\n"
        "    or calc.is_empty(data[3])\n"
        "    or data[4] > 0\n"
        "    or data[5] < 5\n"
        "    or data[6] < 10\n"
        "    or data[7] != 0\n"
        ")"
    )


def test_and_or_on_one_line_has_no_extra_parentheses():
    # ast.unparse alone writes "and (data[2] >= 100)" and "and (not calc.is_empty(data[1]))".
    assert readable_code("(1 if ((data[0] > 0) and (data[1] < 5) and (data[2] >= 100)) else 0)") == "1 if data[0] > 0 and data[1] < 5 and data[2] >= 100 else 0"
    assert readable_code("(1 if ((data[0] > 0) and (not calc.is_empty(data[1]))) else 0)") == "1 if data[0] > 0 and not calc.is_empty(data[1]) else 0"
    assert readable_code("(a or (b and c and (d < 3)) or e)") == "a or b and c and d < 3 or e"
