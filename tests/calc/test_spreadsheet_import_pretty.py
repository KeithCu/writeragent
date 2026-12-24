# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Layout of converted =PY() code: no redundant parentheses, long code broken at IF branches."""

from __future__ import annotations

import ast
import time

import pytest

from plugin.calc.spreadsheet_import.pretty import LINE_WIDTH, named_code, readable_code
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.contrib.smolagents.local_python_executor import LocalPythonExecutor
from plugin.scripting.venv.compiled_executor import CompiledPythonExecutor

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


def _expression(body: list[ast.stmt]) -> ast.expr:
    (statement,) = body
    if isinstance(statement, ast.If):
        return ast.IfExp(test=statement.test, body=_expression(statement.body), orelse=_expression(statement.orelse))
    assert isinstance(statement, ast.Expr)
    return statement.value


def test_redundant_parentheses_go():
    assert readable_code("((data[0] + data[1]) * 2)") == "(data[0] + data[1]) * 2"
    assert readable_code("(data[0] - (data[1] - data[2]))") == "data[0] - (data[1] - data[2])"
    assert readable_code("((data[0] ** 2) ** 3)") == "(data[0] ** 2) ** 3"
    assert readable_code("(1 if (data[0] > 2) else 0)", statements=False) == "1 if data[0] > 2 else 0"


def test_top_level_if_is_an_if_block():
    assert readable_code(_code(_IFS)) == (
        "if calc.eq(data, 'Apple'):\n"
        "\t'Fruit'\n"
        "elif calc.eq(data, 'Potato'):\n"
        "\t'Veg'\n"
        "elif calc.eq(data, 'Steak'):\n"
        "\t'Meat'\n"
        "elif 1:\n"
        "\t'Misc'\n"
        "else:\n"
        "\tcalc.na()"
    )
    assert readable_code(_code("=IF(A1>5;10)")) == "if data > 5:\n\t10\nelse:\n\tFalse"


def test_if_in_a_branch_is_a_nested_block():
    assert readable_code(_code("=IF(A1>1;IF(B1>2;3;4);5)")) == (
        "if data[0] > 1:\n"
        "\tif data[1] > 2:\n"
        "\t\t3\n"
        "\telse:\n"
        "\t\t4\n"
        "else:\n"
        "\t5"
    )


def test_statements_false_keeps_one_expression():
    assert readable_code(_code(_IFS), statements=False) == (
        "(\n"
        "\t'Fruit' if calc.eq(data, 'Apple')\n"
        "\telse 'Veg' if calc.eq(data, 'Potato')\n"
        "\telse 'Meat' if calc.eq(data, 'Steak')\n"
        "\telse 'Misc' if 1\n"
        "\telse calc.na()\n"
        ")"
    )
    assert readable_code("(1 if (data[0] > 2) else 0)", statements=False) == "1 if data[0] > 2 else 0"


def test_short_start_stays_on_the_line_of_a_long_if():
    assert readable_code(_code(_GROWTH)) == (
        "data[0] * (1 + (\n"
        "\tdata[2] if data[1] <= 5\n"
        "\telse data[2] + (calc.arith_cells(data[3]) - data[2]) * (data[1] - 5) / 5\n"
        "))"
    )


@pytest.mark.parametrize("statements", [True, False])
@pytest.mark.parametrize("formula", [_IFS, _GROWTH, _DCF, "=SUMPRODUCT((A1:A3>0)*ROW(A1:A3))", "=-(-(A1))^2"])
def test_layout_is_the_same_python(formula, statements):
    code = _code(formula)
    text = readable_code(code, statements=statements)
    assert text is not None
    assert ast.dump(_expression(ast.parse(text).body)) == ast.dump(ast.parse(code, mode="eval").body)
    assert all(len(line.expandtabs(4)) <= LINE_WIDTH for line in text.splitlines())
    assert not any(line.startswith(" ") for line in text.splitlines())


def _then_nested_if(depth: int) -> str:
    expr = "9"
    for i in range(depth, 0, -1):
        expr = f"IF(A1>{i};{expr};{i})"
    return "=" + expr


def _balanced_if_tree(depth: int) -> str:
    def build(level: int, leaf: int) -> tuple[str, int]:
        if level == 0:
            return str(leaf), leaf + 1
        left, leaf = build(level - 1, leaf)
        right, leaf = build(level - 1, leaf)
        return f"IF(A1>{level};{left};{right})", leaf

    expr, _leaf = build(depth, 0)
    return "=" + expr


def test_deep_nested_if_is_nested_blocks():
    for depth in (10, 20, 30):
        code = _code(_then_nested_if(depth))
        text = readable_code(code)
        lines = text.splitlines()
        assert lines[0] == "if data > 1:"
        assert lines[1] == "\tif data > 2:"
        assert ast.dump(_expression(ast.parse(text).body)) == ast.dump(ast.parse(code, mode="eval").body)

    code_bal = _code(_balanced_if_tree(5))
    text_bal = readable_code(code_bal)
    assert text_bal.splitlines()[0] == "if data > 5:"
    assert ast.dump(_expression(ast.parse(text_bal).body)) == ast.dump(ast.parse(code_bal, mode="eval").body)


def test_a_tab_counts_as_four_columns():
    total = " + ".join(["data[0]"] * 10)  # 97 characters: 101 columns after one tab
    assert readable_code(f"({total} if data[1] else 0)") == (
        "if data[1]:\n\t(\n\t\tdata[0]\n" + "\t\t+ data[0]\n" * 9 + "\t)\nelse:\n\t0"
    )


def test_code_that_is_not_one_expression_is_kept():
    assert readable_code("x = 1") == "x = 1"


def test_deep_nesting_is_laid_out_quickly():
    # Each level used to be laid out twice: 12 levels took 44 seconds, 30 would not finish.
    code = "(" * 60 + "data[0]" + "".join(f" * data[1]) + {i}.25)" for i in range(30))
    started = time.perf_counter()
    text = readable_code(code)
    assert text is not None and "\n" in text
    assert time.perf_counter() - started < 5


def test_deep_nested_calls_do_not_reunparse_subtrees(monkeypatch: pytest.MonkeyPatch):
    formula = "A2"
    for _n in range(20):
        formula = f"ROUND(SUM({formula};B2);2)"
    code = _code("=" + formula, "D2")

    real_unparse = ast.unparse
    calls = 0

    def counting_unparse(node: ast.AST) -> str:
        nonlocal calls
        calls += 1
        return real_unparse(node)

    monkeypatch.setattr(ast, "unparse", counting_unparse)
    text = readable_code(code)
    assert "\n" in text
    assert calls < 1000


def test_a_long_and_or_has_one_test_per_line():
    and_formula = '=IF(AND(A1>0;B1<5;C1>=100;D1<>"";E1>0;F1<5;G1<10);1;0)'
    assert readable_code(_code(and_formula)) == (
        "if (\n"
        "\tdata[0] > 0\n"
        "\tand data[1] < 5\n"
        "\tand data[2] >= 100\n"
        "\tand not calc.is_empty(data[3])\n"
        "\tand data[4] > 0\n"
        "\tand data[5] < 5\n"
        "\tand data[6] < 10\n"
        "):\n"
        "\t1\n"
        "else:\n"
        "\t0"
    )
    or_formula = '=OR(A1>0;B1<5;C1>=100;D1="";E1>0;F1<5;G1<10;H1<>0)'
    assert readable_code(_code(or_formula)) == (
        "(\n"
        "\tdata[0] > 0\n"
        "\tor data[1] < 5\n"
        "\tor data[2] >= 100\n"
        "\tor calc.is_empty(data[3])\n"
        "\tor data[4] > 0\n"
        "\tor data[5] < 5\n"
        "\tor data[6] < 10\n"
        "\tor data[7] != 0\n"
        ")"
    )


def test_and_or_on_one_line_has_no_extra_parentheses():
    # ast.unparse alone writes "and (data[2] >= 100)" and "and (not calc.is_empty(data[1]))".
    assert readable_code("(1 if ((data[0] > 0) and (data[1] < 5) and (data[2] >= 100)) else 0)", statements=False) == "1 if data[0] > 0 and data[1] < 5 and data[2] >= 100 else 0"
    assert readable_code("(1 if ((data[0] > 0) and (not calc.is_empty(data[1]))) else 0)", statements=False) == "1 if data[0] > 0 and not calc.is_empty(data[1]) else 0"
    assert readable_code("(a or (b and c and (d < 3)) or e)") == "a or b and c and d < 3 or e"


def test_named_code_all_named():
    assert named_code("calc.round_((data[0] * data[1]), 2)", ["price", "qty"]) == (
        "price, qty = data\ncalc.round_(price * qty, 2)"
    )


def test_named_code_some_named():
    assert named_code("((data[0] + data[1]) * data[2])", ["a", None, "c"]) == (
        "a, c = data[0], data[2]\n(a + data[1]) * c"
    )


def test_named_code_brackets_first_line_over_line_width():
    long_names = [f"very_long_input_name_{i}" for i in range(6)]
    expr = " + ".join(f"data[{i}]" for i in range(6))
    text = named_code(expr, long_names)
    assert text is not None
    expected_first = "(\n" + "".join(f"\t{name},\n" for name in long_names) + ") = data"
    assert text.startswith(expected_first + "\n")
    assert all(len(line.expandtabs(4)) <= LINE_WIDTH for line in text.splitlines())


def test_named_code_returns_none_when_name_is_already_used():
    # COUNTBLANK uses "for x in ..."; naming an input "x" would capture it.
    assert named_code("sum(1 for x in np.asarray(data[0]).ravel() if x is None or x == '') + data[1]", ["x", "other"]) is None
    assert named_code("calc.round_((data[0] * data[1]), 2)", ["calc", "qty"]) is None


def test_named_code_keeps_data_index_inside_string_constant():
    assert named_code("calc.join('data[0]', data[0], data[1])", ["first", "second"]) == (
        "first, second = data\ncalc.join('data[0]', first, second)"
    )


def test_named_code_puts_the_if_block_after_the_names():
    code = "(((data[0] * 0.15) + (data[1] * 0.05)) if (data[0] > 100000) else (data[0] * 0.05))"
    assert named_code(code, ["price", "qty"]) == (
        "price, qty = data\n"
        "if price > 100000:\n"
        "\tprice * 0.15 + qty * 0.05\n"
        "else:\n"
        "\tprice * 0.05"
    )
    assert named_code(code, ["price", "qty"], statements=False) == (
        "price, qty = data\n"
        "price * 0.15 + qty * 0.05 if price > 100000 else price * 0.05"
    )


class _RestoreData(ast.NodeTransformer):
    def __init__(self, to_index: dict[str, int]) -> None:
        self.to_index = to_index

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if node.id in self.to_index and isinstance(node.ctx, ast.Load):
            return ast.copy_location(
                ast.Subscript(
                    value=ast.Name("data", ast.Load()),
                    slice=ast.Constant(self.to_index[node.id]),
                    ctx=ast.Load(),
                ),
                node,
            )
        return node


_TWELVE_NAMED_CASES = [
    ("C21", "=ROUND(+C16/(1-C20)+(C18+C19);4)-C16", ["index", "fuel", "comm", "surcharges"]),
    ("H7", "=ROUND(G7*(1+H19);2)", ["revenue", "revenue_growth"]),
    ("H5", '=SUMIFS(F21:F35;C21:C35;"Sales";D21:D35;"London")', ["bonus", "department", "city"]),
    ("E10", '=IF(C10="";"";D10-C10)', ["start_date", "start_date_cell", "end_date"]),
    ("E12", '=IF(E6="Unlevered";E7*(1+(1-E11)*E10);E7)', ["beta_input_type", "beta_input", "tax_rate", "debt_equity"]),
    ("K4", '=IF(OR(G4<0.5;H4<0.5;I4<0.5;J4=0);"Yes";"No")', ["maximum_percentage", "company_philosophy_test", "financial_skills_test", "pass_fail"]),
    ("G6", '=MAX(SARON_FLOOR;IF(F6="";0;F6))', ["saron_floor", "saron", "saron_cell"]),
    ("B70", "=IF(A70=A69;1;0)", ["employee_code", "employee_code_above"]),
    ("F3", '=IF(E3=E2;"Same";"New")', ["package", "package_above"]),
    ("D3", "=IF(C3-B3>9/24;C3-B3-$E$45;IF(C3-B3>6/24;C3-B3-$E$44;C3-B3))", ["ende", "beginn", "pausenzeit_9_10_stunden", "pausenzeit_6_9_stunden"]),
    ("C5", "=ROUND('Historical FS'.C41/SUM('Historical FS'.C55:C56);4)", ["net_profit", None]),
    ("H40", "=ROUND(SUM(H1:H37)/G40;2)", ["kwh", None]),
]


@pytest.mark.parametrize(("cell", "formula", "names"), _TWELVE_NAMED_CASES)
def test_named_code_roundtrips_to_same_ast(cell: str, formula: str, names: list[str | None]):
    res = translate_formula(formula, cell, names={"SARON_FLOOR": "$Sheet1.$A$1"})
    assert res.ok and res.code
    text = named_code(res.code, names)
    assert text is not None
    module = ast.parse(text, mode="exec")
    assert isinstance(module.body[0], ast.Assign)
    to_index = {name: i for i, name in enumerate(names) if name is not None}
    restored = _RestoreData(to_index).visit(_expression(module.body[1:]))
    assert ast.dump(restored) == ast.dump(ast.parse(res.code, mode="eval").body)


@pytest.mark.parametrize("engine", [LocalPythonExecutor, CompiledPythonExecutor], ids=["walker", "compiled"])
@pytest.mark.parametrize(
    ("formula", "names", "data", "expected"),
    [
        pytest.param("=IF(A1>100000;A1*0.15+B1*0.05;IF(A1>50000;A1*0.1+B1*0.03;A1*0.05))", ["sales", "bonus"], [120000, 10], 18000.5, id="named_if_branch"),
        pytest.param("=IF(A1>100000;A1*0.15+B1*0.05;IF(A1>50000;A1*0.1+B1*0.03;A1*0.05))", ["sales", "bonus"], [70000, 20], 7000.6, id="named_elif_branch"),
        pytest.param("=IF(A1>100000;A1*0.15+B1*0.05;IF(A1>50000;A1*0.1+B1*0.03;A1*0.05))", [], [10, 30], 0.5, id="unnamed_else_branch"),
        pytest.param("=IF(A1>50000;D1;IF(A1>10;ABS(1)*A1;B1))", ["sales", "spare", "bonus"], [70000, None, 5], None, id="named_if_branch_none"),
        pytest.param("=IF(A1>50000;D1;IF(A1>10;ABS(1)*A1;B1))", ["sales", "spare", "bonus"], [5, None, None], None, id="named_else_branch_none"),
    ],
)
def test_if_block_gives_the_taken_branch_in_both_engines(engine, formula, names, data, expected):
    code = _code(formula)
    block = named_code(code, names) or readable_code(code)
    expr = readable_code(code, statements=False)
    assert block is not None and expr is not None

    block_exec = engine(additional_authorized_imports=[])
    block_exec.send_tools({})
    block_exec.state["data"] = data

    expr_exec = engine(additional_authorized_imports=[])
    expr_exec.send_tools({})
    expr_exec.state["data"] = data

    block_out = block_exec(block).output
    expr_out = expr_exec(expr).output
    assert block_out == expected
    assert block_out == expr_out
