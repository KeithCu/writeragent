# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for =PYTHON() formula parse/rebuild (no LibreOffice)."""

from __future__ import annotations

import ast
import io

import deal
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from plugin.calc.python.formula_edit import (
    MAX_LITERAL_UNITS,
    PyFormula,
    _literal_pieces,
    _parse_quoted_string,
    _parse_unquoted_code_arg,
    assemble_python_formula,
    build_data_suffix,
    escape_code_for_formula,
    format_data_binding_display,
    format_data_binding_text,
    format_excel_data_range,
    format_py_data_range,
    normalize_formula_string,
    parse_data_binding_text,
    py_code_arg_is_cell_ref,
    quote_code_for_formula,
    repair_py_code_newlines,
    split_long_py_code,
    unquoted_paren_excess,
)
from plugin.calc.spreadsheet_import.preprocess import normalize_lo_formula_for_parse
from plugin.framework.deal_shim import DEAL_MAX_CELL_REF, DEAL_MAX_SHAPE_DIM, DEAL_MAX_SOURCE
from plugin.framework.text_tokens import utf16_units
from tests.harness.crosshair import CROSSHAIR_ERROR_RE, find_crosshair
from tests.harness.strip_bundle import deal_pre_present, expect_pre_or_body, skip_if_release_build
from tests.harness.vhs_budget import vhs_max_examples


def test_parse_simple():
    parts = PyFormula.parse('=PYTHON("result = 1")')
    assert parts is not None
    assert parts.code == "result = 1"
    assert parts.data_suffix == ")"


def test_parse_with_data_range():
    parts = PyFormula.parse('=PYTHON("result = 1"; A1:B10)')
    assert parts is not None
    assert parts.code == "result = 1"
    assert "A1:B10" in parts.data_suffix


def test_parse_with_comma_data_range():
    """getFormula() may use comma separators (e.g. en-US locale or XLSX import)."""
    parts = PyFormula.parse('=PYTHON("np.mean(data)",A2:C2)')
    assert parts is not None
    assert parts.code == "np.mean(data)"
    assert "A2:C2" in parts.data_suffix
    assert format_data_binding_display(parts.data_suffix) == "A2:C2"


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param('=PYTHON("say ""hi""")', 'say "hi"', id="test_parse_escaped_quotes"),
        pytest.param('=PYTHON("a\nb")', "a\nb", id="test_parse_multiline"),
        pytest.param('=PYTHON("sp.prime(100)")', "sp.prime(100)", id="test_parse_sp_prime_quoted"),
        pytest.param("=PYTHON(sp.prime(100))", "sp.prime(100)", id="test_parse_unquoted_code"),
    ],
)
def test_parse_escaped_quotes(value, expected):
    parts = PyFormula.parse(value)
    assert parts is not None
    assert parts.code == expected


def test_replace_preserves_data():
    old = '=PYTHON("result = 1"; Sheet1.A1:B2)'
    parts = PyFormula.parse(old)
    assert parts is not None
    new = parts.render("result = 2")
    assert new.startswith('=PYTHON("result = 2"')
    assert "Sheet1.A1:B2" in new
    reparsed = PyFormula.parse(new)
    assert reparsed is not None
    assert reparsed.code == "result = 2"


def test_replace_escapes_quotes():
    old = '=PYTHON("x = 1")'
    parts = PyFormula.parse(old)
    assert parts is not None
    new = parts.render('x = "a"')
    assert '""a""' in new
    parsed_new = PyFormula.parse(new)
    assert parsed_new is not None
    assert parsed_new.code == 'x = "a"'


def test_non_python_returns_none():
    assert PyFormula.parse("=SUM(A1)") is None


@pytest.mark.parametrize(
    ("formula", "expected_formula", "expected_code"),
    [
        pytest.param(
            '=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY("import pandas as pd\\nimport numpy as np\\nresult = 1";A1:B5)',
            '=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY("import pandas as pd\nimport numpy as np\nresult = 1";A1:B5)',
            "import pandas as pd\nimport numpy as np\nresult = 1",
            id="issue_shape_keeps_prefix_and_suffix",
        ),
        pytest.param(
            '=PY("x = ""a\\nb""\\nresult = x")',
            '=PY("x = ""a\\nb""\nresult = x")',
            'x = "a\\nb"\nresult = x',
            id="string_escape_kept",
        ),
        pytest.param(
            '=PY("# total\\nresult = 6 * 7")',
            '=PY("# total\nresult = 6 * 7")',
            "# total\nresult = 6 * 7",
            id="comment_first_repaired",
        ),
        pytest.param(
            '=PY("x = ""a\\nb""\nresult = x")',
            '=PY("x = ""a\\nb""\nresult = x")',
            'x = "a\\nb"\nresult = x',
            id="valid_multiline_with_string_escape_unchanged",
        ),
        pytest.param(
            '=PY("result = ""\\n"".join([""a"",""b""])")',
            '=PY("result = ""\\n"".join([""a"",""b""])")',
            'result = "\\n".join(["a","b"])',
            id="single_line_string_escape_unchanged",
        ),
        pytest.param(
            '=PY("for v in data:\\n    total += v\\nresult = total")',
            '=PY("for v in data:\n    total += v\nresult = total")',
            "for v in data:\n    total += v\nresult = total",
            id="for_loop_repaired",
        ),
        pytest.param(
            '=PY("x = 1\\n\\tresult = x")',
            '=PY("x = 1\\n\\tresult = x")',
            None,
            id="unparseable_after_repair_unchanged",
        ),
        pytest.param(
            '=PY("p = ""C:\\notes""\\nresult = p")',
            '=PY("p = ""C:\\notes""\nresult = p")',
            'p = "C:\\notes"\nresult = p',
            id="string_drive_path_kept",
        ),
        pytest.param(
            '=CONCAT("a\\nb")',
            '=CONCAT("a\\nb")',
            None,
            id="non_py_unchanged",
        ),
        pytest.param(
            '=PY(sp.prime(100))',
            '=PY(sp.prime(100))',
            None,
            id="unquoted_py_unchanged",
        ),
        pytest.param(
            '=PY(CONCAT("x = 1\\nresult = x"))',
            '=PY(CONCAT("x = 1\\nresult = x"))',
            None,
            id="unquoted_py_with_backslash_n_unchanged",
        ),
        pytest.param(
            '=PY($A$1; C1:C10)',
            '=PY($A$1; C1:C10)',
            None,
            id="cell_ref_unchanged",
        ),
        pytest.param(
            '=PY(A1;"a\\nb")',
            '=PY(A1;"a\\nb")',
            None,
            id="cell_ref_with_backslash_n_unchanged",
        ),
        pytest.param(
            '=PY("result = 1  # a\\nb")',
            '=PY("result = 1  # a\nb")',
            "result = 1  # a\nb",
            id="trailing_comment_backslash_n_accepted_tradeoff",
        ),
        pytest.param(
            '=PY("result = 1  # C:\\new")',
            '=PY("result = 1  # C:\\new")',
            "result = 1  # C:\\new",
            id="comment_drive_path_kept",
        ),
        pytest.param(
            '=PY("# C:\\names\\nresult = 1")',
            '=PY("# C:\\names\nresult = 1")',
            "# C:\\names\nresult = 1",
            id="comment_drive_path_before_line_break",
        ),
        pytest.param(
            '=PY("result = 1  # C:\\names\\nresult = result + 1")',
            '=PY("result = 1  # C:\\names\nresult = result + 1")',
            "result = 1  # C:\\names\nresult = result + 1",
            id="trailing_comment_drive_path_before_line_break",
        ),
        pytest.param(
            f'=PY("x = \'{"a" * 600}\'\\ny = \'{"b" * 600}\'\\nresult = len(x) + len(y)")',
            f'=PY("x = \'{"a" * 600}\'\n"&"y = \'{"b" * 600}\'\nresult = len(x) + len(y)")',
            f"x = '{'a' * 600}'\ny = '{'b' * 600}'\nresult = len(x) + len(y)",
            id="long_code_repaired_and_split",
        ),
    ],
)
def test_repair_py_code_newlines(formula: str, expected_formula: str, expected_code: str | None) -> None:
    repaired = repair_py_code_newlines(formula)
    assert repaired == expected_formula
    assert repair_py_code_newlines(repaired) == repaired
    if expected_code is not None:
        parts = PyFormula.parse(repaired)
        assert parts is not None
        assert parts.code == expected_code
        ast.parse(parts.code)
        assert all(utf16_units(piece) <= MAX_LITERAL_UNITS for piece in _literal_pieces(parts.code))


def test_py_code_arg_is_cell_ref():
    assert py_code_arg_is_cell_ref("A1") is True
    assert py_code_arg_is_cell_ref("$A$1") is True
    assert py_code_arg_is_cell_ref("$A1") is True
    assert py_code_arg_is_cell_ref("A$1") is True
    assert py_code_arg_is_cell_ref("Sheet1.A1") is True
    assert py_code_arg_is_cell_ref("Sheet1!$B$2") is True
    assert py_code_arg_is_cell_ref("'My Sheet'.$B$2") is True
    assert py_code_arg_is_cell_ref("A1:A10") is False
    assert py_code_arg_is_cell_ref("A1:B10") is False
    assert py_code_arg_is_cell_ref("A1+B1") is False
    assert py_code_arg_is_cell_ref("sp.prime(100)") is False
    assert py_code_arg_is_cell_ref('result = 1') is False
    assert py_code_arg_is_cell_ref("np.sum(data)") is False
    assert py_code_arg_is_cell_ref("") is False
    assert py_code_arg_is_cell_ref("Missing.A1") is True


def test_py_formula_has_unquoted_code_ref():
    assert PyFormula.parse("=PY($A$1; C1:C10)").code_is_ref is True
    assert PyFormula.parse("=PY(A1)").code_is_ref is True
    assert PyFormula.parse("=PY($A1)").code_is_ref is True
    assert PyFormula.parse("=PY(A$1)").code_is_ref is True
    assert PyFormula.parse("=PYTHON($A$1; C1:C10)").code_is_ref is True
    assert PyFormula.parse("=PY(Sheet1.$B$2)").code_is_ref is True
    assert PyFormula.parse("=PY('My Sheet'.A1)").code_is_ref is True
    assert PyFormula.parse("=PY($A$1; B1:B10; C1:C10)").code_is_ref is True
    assert PyFormula.parse('=PY("A1")').code_is_ref is False
    assert PyFormula.parse('=PY("A1"; C1:C10)').code_is_ref is False
    assert PyFormula.parse('=PY("result = 1"; A1)').code_is_ref is False
    assert PyFormula.parse("=PY(sp.prime(100))").code_is_ref is False
    assert PyFormula.parse("=PY(A1:A10)").code_is_ref is False
    assert PyFormula.parse("=PY(A1+B1)").code_is_ref is False


def test_unquoted_code_arg_skips_string_literals():
    parts = PyFormula.parse('=PY(foo(")"); A1)')
    assert parts is not None and parts.code == 'foo(")")'


def test_unquoted_code_arg_skips_quoted_sheet_name_delimiters():
    parts = PyFormula.parse("=PY('Smith, John'.A1;B1)")
    assert parts is not None
    assert parts.code == "'Smith, John'.A1"
    assert parts.code_is_ref is True
    assert parts.data_args() == ["B1"]


def test_parse_fully_qualified_addin_original_name():
    """LibreOffice getFormula() stores service.method, not the short PY token."""
    fq = "=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY($A$1; C1:C1)"
    parts = PyFormula.parse(fq)
    assert parts is not None
    assert parts.code == "$A$1"
    assert py_code_arg_is_cell_ref(parts.code)
    assert "C1:C1" in parts.data_suffix
    assert parts.code_is_ref is True
    librepy = '=ORG.EXTENSION.LIBREPY.PYTHONFUNCTION.PYTHON("result = 2")'
    lp = PyFormula.parse(librepy)
    assert lp is not None
    assert lp.code == "result = 2"


def test_parse_sheet_qualified_and_two_range_code_refs():
    quoted = PyFormula.parse("=PY('My Sheet'.$B$2; C1:C10)")
    assert quoted is not None
    assert quoted.code == "'My Sheet'.$B$2"
    assert py_code_arg_is_cell_ref(quoted.code)
    two = PyFormula.parse("=PY($A$1; B1:B10; C1:C10)")
    assert two is not None
    assert parse_data_binding_text(format_data_binding_display(two.data_suffix)) == [
        "B1:B10",
        "C1:C10",
    ]


def test_normalize_array_and_no_equals():
    assert normalize_formula_string('{PYTHON("x")}') == '=PYTHON("x")'
    assert PyFormula.parse('{PYTHON("x")}') is not None


def test_build_new_formula_empty():
    assert PyFormula.compose("", []) == '=PY("")'


def test_build_new_formula_escapes():
    assert '""' in PyFormula.compose('say "hi"', [])


def test_rebuild_preserves_data_suffix_from_parts():
    parts = PyFormula.parse('=PYTHON("x"; A1:B2; C3)')
    assert parts is not None
    rebuilt = parts.render("y = 1")
    assert "A1:B2" in rebuilt
    assert "C3" in rebuilt
    reparsed = PyFormula.parse(rebuilt)
    assert reparsed is not None
    assert reparsed.code == "y = 1"


def test_format_data_binding_display():
    assert format_data_binding_display(")") == ""
    assert format_data_binding_display("; A1:B10)") == "A1:B10"
    assert format_data_binding_display(";A1:B10)") == "A1:B10"
    assert format_data_binding_display(";A1; C1:C5)") == "A1; C1:C5"


def test_parse_data_binding_text_single():
    assert parse_data_binding_text("A1:C1") == ["A1:C1"]
    assert parse_data_binding_text("  Sheet1.A1:B2  ") == ["Sheet1.A1:B2"]


def test_parse_data_binding_text_multi():
    assert parse_data_binding_text("A1:C1, C1:C5") == ["A1:C1", "C1:C5"]
    assert parse_data_binding_text("A1; C1:C5") == ["A1", "C1:C5"]
    assert parse_data_binding_text("[A1:C1, C1:C5]") == ["A1:C1", "C1:C5"]


def test_parse_data_binding_text_empty():
    assert parse_data_binding_text("") == []
    assert parse_data_binding_text("   ") == []


def test_parse_data_binding_text_quoted_sheet_names():
    assert parse_data_binding_text("'My,Sheet'.A1, B2") == ["'My,Sheet'.A1", "B2"]
    assert parse_data_binding_text("'My;Sheet'!A1") == ["'My;Sheet'!A1"]
    assert parse_data_binding_text("'O''Brien'.A1; B2") == ["'O''Brien'.A1", "B2"]
    built = PyFormula.compose("x", ["'My,Sheet'.A1", "B2"])
    parsed = PyFormula.parse(built)
    assert parsed is not None
    assert parse_data_binding_text(format_data_binding_display(parsed.data_suffix)) == ["'My,Sheet'.A1", "B2"]


def test_unicode_sheet_names_round_trip():
    built = PyFormula.compose("x", ["Données.A1:A5"])
    parsed = PyFormula.parse(built)
    assert parsed is not None
    assert parsed.data_args() == ["'Données'.A1:A5"]
    text = format_data_binding_text(parsed.data_args())
    assert parse_data_binding_text(text) == ["'Données'.A1:A5"]
    assert format_py_data_range("Q1-2026.A1") == "'Q1-2026'.A1"
    assert format_excel_data_range("日本.A1") == "'日本'!A1"
    long_sheet = "'" + "Q" * 70 + "'.A1"
    assert format_py_data_range(long_sheet) == "Q" * 70 + ".A1"


def test_build_data_suffix():
    assert build_data_suffix([]) == ")"
    assert build_data_suffix(["A1:B10"]) == ";A1:B10)"
    assert build_data_suffix(["A1:B10", "C1:C5"]) == ";A1:B10;C1:C5)"


def test_format_py_and_excel_data_range_real_sheets():
    """Product ranges format sheet-qualified cell and range references correctly."""
    assert format_py_data_range("Sheet.A1") == "Sheet.A1"
    assert format_py_data_range("'$Prices'.F:F") == "'$Prices'.F:F"
    assert format_excel_data_range("'$Prices'.F:F") == "'$Prices'!F:F"
    assert format_py_data_range("$Sheet1.$A$1") == "$Sheet1.$A$1"
    assert format_py_data_range("'My Sheet'.A1") == "'My Sheet'.A1"
    assert format_py_data_range("My Sheet.A1") == "'My Sheet'.A1"
    assert format_py_data_range("Sheet!A1") == "Sheet.A1"
    assert format_py_data_range("O'Brien.A1") == "'O''Brien'.A1"
    assert format_py_data_range("'O''Brien'.A1") == "'O''Brien'.A1"
    assert format_excel_data_range("Sheet!A1") == "Sheet!A1"
    assert format_excel_data_range("Sheet.A1") == "Sheet!A1"
    assert format_excel_data_range("'My Sheet'.A1") == "'My Sheet'!A1"
    assert format_excel_data_range("My Sheet.A1") == "'My Sheet'!A1"
    assert format_excel_data_range("O'Brien.A1") == "'O''Brien'!A1"
    assert format_excel_data_range("'O''Brien'.A1") == "'O''Brien'!A1"
    assert format_py_data_range("'My.Sheet'.A1:B2") == "'My.Sheet'.A1:B2"
    assert format_py_data_range("'My.Sheet'!A1:B2") == "'My.Sheet'.A1:B2"
    assert format_excel_data_range("'My.Sheet'.A1:B2") == "'My.Sheet'!A1:B2"
    assert format_excel_data_range("'My.Sheet'!A1:B2") == "'My.Sheet'!A1:B2"
    assert format_py_data_range("'My!Sheet'.A1") == "'My!Sheet'.A1"
    assert format_excel_data_range("'My!Sheet'!A1") == "'My!Sheet'!A1"
    assert format_py_data_range("'My!Sheet'!A1") == "'My!Sheet'.A1"
    assert format_py_data_range("'My.Sheet' . A1") == "'My.Sheet'.A1"
    assert format_py_data_range("A1.B5") == "A1.B5"
    assert format_excel_data_range("A1.B5") == "A1.B5"
    assert format_py_data_range("$Sheet1.$A$1") == "$Sheet1.$A$1"
    assert format_excel_data_range("$Sheet1.$A$1") == "$Sheet1!$A$1"
    assert format_excel_data_range("Sheet1.A1") == "Sheet1!A1"
    assert format_excel_data_range("Sheet1.A1:B10") == "Sheet1!A1:B10"
    assert format_excel_data_range("Data2.A1") == "Data2!A1"
    assert format_excel_data_range("Q1.A1") == "Q1.A1"
    assert format_py_data_range("Sheet1.A1") == "Sheet1.A1"
    assert format_excel_data_range("!A1") == "!A1"
    assert format_py_data_range("!A1") == "''.A1"
    assert build_data_suffix(["Sheet.A1"]) == ";Sheet.A1)"
    assert build_data_suffix(["'My Sheet'.A1"]) == ";'My Sheet'.A1)"
    assert build_data_suffix(["Sheet!A1"], separator=",") == ",Sheet!A1)"
    assert build_data_suffix(["My Sheet.A1"], separator=",") == ",'My Sheet'!A1)"


@pytest.mark.parametrize(
    "suffix",
    [
        ";1.5)",
        ";INDEX(Code.A1:A9;2))",
        ";SUM(1.5;Code.A1))",
        ";A1&Code.B1)",
        ";A1-Code.B1)",
        ";Q1-Budget.A1)",
        ";A1-$Code.B1)",
        ";A1-'My Sheet'.B1)",
        ";A1-$'My-Long Sheet'.B1)",
        ";-'My Sheet'.A1)",
        ";A1-B1-Code.C1)",
        ";ABS(A1)-Code.B1)",
        ";ABS(A1-B1)&Code.C1)",
        ";\"a&b\"&Code.A1)",
        ";\"x\"&'My Sheet'.A1)",
        ";Code.A1:A9*2)",
        ";;A1)",
        ";A1;;B1)",
        ";Sheet1.A1:B2)",
        ";'My Sheet'.A1)",
        ";$Sheet1.$A$1:$B$2;'P&L'.F:F)",
    ],
)
def test_data_args_survive_a_rebuild_unchanged(suffix):
    """Only a whole sheet-qualified range is re-quoted, and every argument keeps its position."""
    formula = f'=PY("d"{suffix}'
    parts = PyFormula.parse(formula)
    assert parts is not None
    assert PyFormula.compose(parts.code, parts.data_args()) == formula


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("Budget (2).A1:B2", "'Budget (2)'.A1:B2"),
        ("My-Sheet.A:B", "'My-Sheet'.A:B"),
        ("2024-Budget.A1", "'2024-Budget'.A1"),
        ("P&L.A1:B2", "'P&L'.A1:B2"),
        ("P&L!A1", "'P&L'.A1"),
        ("R&D.A1", "'R&D'.A1"),
        ("My Sheet.Total", "'My Sheet'.Total"),
        ("My Sheet.Umsätze", "'My Sheet'.Umsätze"),
    ],
)
def test_typed_sheet_name_is_still_quoted(typed, expected):
    assert format_py_data_range(typed) == expected


def test_rebuild_python_formula_with_data():
    formula = PyFormula.compose("np.sum(data)", ["A1:A10"])
    assert formula == '=PY("np.sum(data)";A1:A10)'
    reparsed = PyFormula.parse(formula)
    assert reparsed is not None
    assert reparsed.code == "np.sum(data)"


def test_parse_py_alias():
    parts = PyFormula.parse('=PY("result = 1"; A1:B10)')
    assert parts is not None
    assert parts.code == "result = 1"
    assert parts.prefix.upper().startswith("=PY(")
    assert "A1:B10" in parts.data_suffix


def test_format_data_binding_text_round_trip():
    args = ["A1:B10", "C1:C5"]
    text = format_data_binding_text(args)
    assert parse_data_binding_text(text) == args


def test_calc_escape_preserves_hand_written_code():
    """escape_code_for_formula quote-escapes only; hand-written code is not rewritten."""
    code = "x = float(1)"
    assert escape_code_for_formula(code) == code
    calc = PyFormula.compose(code, [])
    xlsx = PyFormula.compose(code, [], separator=",")
    assert "float(1)" in calc
    assert "float(1)" in xlsx
    assert xlsx.startswith('=PY("')


def test_normalize_curly_quotes_around_code_string():
    """Smart quotes around the PY code arg become ASCII before parse."""
    formula = '=PY(\u201cresult = 1\u201d)'
    normalized = normalize_formula_string(formula)
    assert '"' in normalized
    assert "\u201c" not in normalized and "\u201d" not in normalized
    parts = PyFormula.parse(normalized)
    assert parts is not None
    assert parts.code == "result = 1"


def test_normalize_keeps_curly_quotes_in_code_payload():
    formula = '=PY("print(\u201chi\u201d)")'
    assert normalize_formula_string(formula) == formula
    parts = PyFormula.parse(formula)
    assert parts is not None and parts.code == 'print(\u201chi\u201d)'
    parts2 = PyFormula.parse('=PY("x = \u2018a\u2019")')
    assert parts2 is not None and parts2.code == "x = \u2018a\u2019"
    parts3 = PyFormula.parse('=PY(\u201cx\u201d; A1)')
    assert parts3 is not None and parts3.code == "x" and "A1" in parts3.data_suffix


def test_normalize_and_parse_bare_py_token():
    """Cluster A: CrossHair check raised PatternError on normalize/parse of ``'PY'``.

    Relib re-parses the PY|PYTHON head regex; a startswith scan must not throw.
    """
    assert normalize_formula_string("PY") == "PY"
    assert PyFormula.parse("PY") is None
    assert normalize_formula_string("PY(") == "=PY("
    assert PyFormula.parse("py(") is None  # still not a complete call
    assert PyFormula.parse('=py("x")') is not None
    assert PyFormula.parse('PYTHON("x")') is not None


def test_sanitize_dtype_float_with_control_chars():
    """Cluster B: escape_code_for_formula and rebuild preserve ``dtype=float`` control characters."""
    nul = "dtype=float\x00"
    soh = ".dtype=float\x01"
    assert escape_code_for_formula(nul) == nul
    assert escape_code_for_formula(soh) == soh
    parts = PyFormula.parse('=PY("x")')
    assert parts is not None
    rebuilt = parts.render(soh)
    assert soh in rebuilt


def test_monaco_save_round_trip_preserves_user_code():
    """Hand-written float("3.5"), int(-3.7), ax.text, np.float survive Monaco save roundtrip."""
    from plugin.calc.python.formula_edit import build_editor_formula_save

    code = 'x = float("3.5")\ny = int(-3.7)\nax.text(1, 2, "hi")\nnp.float64(1)'
    parts = PyFormula.parse(f'=PY("{escape_code_for_formula(code)}")')
    assert parts is not None
    saved = build_editor_formula_save(parsed_parts=parts, new_code=code)
    assert isinstance(saved, str)
    parsed_after = PyFormula.parse(saved)
    assert parsed_after is not None
    assert parsed_after.code == code


def test_assemble_python_formula():
    assert assemble_python_formula("=PY(", "x = 1", ")", quoted=True) == '=PY("x = 1")'
    assert assemble_python_formula("=PY(", 'a"b', ")", quoted=True) == '=PY("a""b")'
    assert assemble_python_formula("=PY(", "A1", ";B1)", quoted=False) == "=PY(A1;B1)"


@pytest.mark.parametrize(
    "code",
    [
        pytest.param("a" * 1022, id="exact_1022"),
        pytest.param("a" * 1023, id="just_over_1023"),
        pytest.param('\tline = "hello"\n' * 325, id="multiline_quotes_tabs_5200"),
        pytest.param("a" * 1021 + "\U0001F600" + "b" * 10, id="emoji_at_cut"),
        pytest.param("a" * 1021 + '""' + "b" * 5, id="quotes_at_cut"),
        pytest.param("\U0001F600" * 1500, id="emoji_1500"),
    ],
)
def test_joined_literals_round_trip(code: str) -> None:
    pieces = _literal_pieces(code)
    assert "".join(pieces) == code
    for piece in pieces:
        assert utf16_units(piece) <= MAX_LITERAL_UNITS
        piece.encode("utf-16-le")

    formula = PyFormula.compose(code, ["A1"])
    if utf16_units(code) == MAX_LITERAL_UNITS:
        assert '"&"' not in formula
    elif utf16_units(code) == MAX_LITERAL_UNITS + 1:
        assert '"&"' in formula

    parsed = PyFormula.parse(formula)
    assert parsed is not None
    assert parsed.code == code
    assert parsed.data_args() == ["A1"]

    rendered = parsed.render(code)
    reparsed = PyFormula.parse(rendered)
    assert reparsed is not None
    assert reparsed.code == code
    assert reparsed.data_args() == ["A1"]


def test_long_code_is_cut_after_a_line_break() -> None:
    pieces = _literal_pieces("x" * 600 + "\n" + "y" * 600)
    assert len(pieces) == 2
    assert pieces[0].endswith("\n")
    assert pieces[0] == "x" * 600 + "\n"
    assert pieces[1] == "y" * 600


def test_parse_reads_joined_literals() -> None:
    spaced = PyFormula.parse('=PY("a" & "b"; A1)')
    assert spaced is not None
    assert spaced.code == "ab"
    assert spaced.data_args() == ["A1"]

    multiline = PyFormula.parse('=PY("a"&\n"b")')
    assert multiline is not None
    assert multiline.code == "ab"

    assert PyFormula.parse('=PY("a"&A1)') is None
    assert PyFormula.parse('=PY("a"&"b"&A1;B1)') is None


def test_normalize_keeps_curly_quotes_in_every_literal() -> None:
    raw = '=PY("a"&"print(\u201chi\u201d)";A1)'
    assert normalize_formula_string(raw) == raw
    parsed = PyFormula.parse(raw)
    assert parsed is not None
    assert parsed.code == 'aprint(\u201chi\u201d)'


def test_split_long_py_code() -> None:
    long_code = "a" * 1500
    raw = f'=PY("{long_code}"; A1)'
    split = split_long_py_code(raw)
    assert split != raw
    assert '"&"' in split
    assert quote_code_for_formula(long_code) in split
    parsed = PyFormula.parse(split)
    assert parsed is not None
    assert parsed.code == long_code
    assert parsed.data_suffix == "; A1)"

    no_eq = split_long_py_code(f'PY("{long_code}")')
    assert no_eq.startswith('=PY("')
    no_eq_parsed = PyFormula.parse(no_eq)
    assert no_eq_parsed is not None and no_eq_parsed.code == long_code

    for unchanged in (
        '=PY("x = 1"; A1)',
        "=SUM(A1)",
        "=PY($A$1;B1)",
        "=PY(sp.prime(100))",
    ):
        assert split_long_py_code(unchanged) == unchanged


def test_dollar_sign_preserved_in_data_args():
    """$ is preserved in emitted data range tokens on rebuild and Monaco save."""
    from plugin.calc.python.formula_edit import build_editor_formula_save

    assert format_py_data_range("$A$1:$B$5") == "$A$1:$B$5"
    assert format_excel_data_range("$A$1:$B$5") == "$A$1:$B$5"
    assert format_py_data_range("Sheet1.$A$1:$B$5") == "Sheet1.$A$1:$B$5"
    assert format_py_data_range("'My Sheet'.$A$1:$B$5") == "'My Sheet'.$A$1:$B$5"

    rebuilt = PyFormula.compose("x = 1", ["$A$1:$B$5"])
    assert rebuilt == '=PY("x = 1";$A$1:$B$5)'

    parts = PyFormula.parse('=PY("x = 1";$A$1:$B$5)')
    assert parts is not None
    saved = build_editor_formula_save(
        parsed_parts=parts,
        new_code="x = 2",
        data_binding_text="$A$1:$B$5",
    )
    assert saved == '=PY("x = 2";$A$1:$B$5)'


def test_rebuild_preserves_prefix():
    """Existing PYTHON, lowercase py, or OriginalName prefixes are kept."""
    cases = (
        '=PYTHON("x = 1")',
        '=py("x = 1")',
        '=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PYTHON("x = 1")',
    )
    for orig in cases:
        parts = PyFormula.parse(orig)
        assert parts is not None
        rebuilt = parts.render("x = 2")
        assert rebuilt.startswith(f'{parts.prefix}"x = 2"')
        rebuilt_data = parts.render("x = 2", data_args=["A1"])
        assert rebuilt_data.startswith(f'{parts.prefix}"x = 2"')


def test_long_multi_range_suffix_parses_under_deal():
    """Data suffix parsing must accept data suffixes longer than DEAL_MAX_TOKEN (64)."""
    ranges = [f"Sheet{i}!$A${i}:$B${i+1}" for i in range(10)]
    suffix = "; " + "; ".join(ranges) + ")"
    formula = f'=PY("x = 1"{suffix}'
    assert len(suffix) > 64
    parts = PyFormula.parse(formula)
    assert parts is not None
    assert parts.code == "x = 1"
    assert parts.data_suffix == suffix


def test_open_end_and_parse_pins():
    assert PyFormula.open_end("=PY(", require_equals=True) == 4
    assert PyFormula.open_end("PY(", require_equals=False) == 3
    assert PyFormula.open_end("PY(", require_equals=True) is None

    assert PyFormula.parse('=PY("x"+1)') is None
    assert PyFormula.parse('=PY("x"; A1)') is not None


# Rewrite wrappers (sanitize/escape/rebuild) are ``# crosshair: off`` — check-all
# drops those FQNs. Data-binding display/parse are also off.
# Keep parse/normalize: nested ensures are inverse_ensure-skipped. Range
# formatters stay on (closed A1/sheet alphabet, DEAL_MAX_TOKEN length).
_CROSSHAIR_TARGETS = (
    "plugin.calc.python.formula_edit._parse_quoted_string",
    "plugin.calc.python.formula_edit.normalize_formula_string",
    "plugin.calc.python.formula_edit.PyFormula.parse",
    "plugin.calc.spreadsheet_import.preprocess.normalize_lo_formula_for_parse",
)

# Avoid Hypothesis inventing NULs / unpaired surrogates that confuse quote lexers.
_CODE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), max_codepoint=127, blacklist_characters="\x00"),
    max_size=40,
)
# Data-binding helpers are ascii_bounded (A1 / range tokens, including ``\x1c``).
_ASCII_BINDING = st.text(
    alphabet=st.characters(min_codepoint=0, max_codepoint=127),
    max_size=30,
)


@pytest.mark.verification
@given(code=_CODE_TEXT)
@settings(max_examples=vhs_max_examples(60, 600), deadline=None)
def test_hypothesis_escape_embed_parse_round_trip(code: str) -> None:
    """escape → embed in =PY("…") → parse recovers code."""
    escaped = escape_code_for_formula(code)
    formula = f'=PY("{escaped}")'
    parts = PyFormula.parse(formula)
    assert parts is not None
    assert parts.code == code
    assert parts.data_suffix == ")"


@pytest.mark.verification
@given(code=_CODE_TEXT)
@settings(max_examples=vhs_max_examples(50, 500), deadline=None)
def test_hypothesis_rebuild_parse_round_trip(code: str) -> None:
    """rebuild(parse(=PY(\"…\"))) preserves sanitized code (Phase 8 #1)."""
    escaped = escape_code_for_formula(code)
    formula = f'=PY("{escaped}")'
    parts = PyFormula.parse(formula)
    assert parts is not None
    rebuilt = parts.render(parts.code)
    again = PyFormula.parse(rebuilt)
    assert again is not None
    assert again.code == parts.code
    assert again.data_suffix == parts.data_suffix
    assert rebuilt.startswith('=PY("')


@pytest.mark.verification
@given(formula=_CODE_TEXT)
@settings(max_examples=vhs_max_examples(40, 400), deadline=None)
def test_hypothesis_normalize_idempotent_after_first(formula: str) -> None:
    once = normalize_formula_string(formula)
    assert normalize_formula_string(once) == once
    assert "\u201c" not in once and "\u201d" not in once


@pytest.mark.verification
@given(inner=_CODE_TEXT.filter(lambda s: not s.startswith('"')))
@settings(max_examples=vhs_max_examples(40, 400), deadline=None)
def test_hypothesis_unquoted_code_never_starts_with_quote(inner: str) -> None:
    result = _parse_unquoted_code_arg(inner)
    assert result is None or not result.startswith('"')


@pytest.mark.verification
@given(body=_CODE_TEXT)
@settings(max_examples=vhs_max_examples(40, 400), deadline=None)
def test_hypothesis_quoted_string_bounds(body: str) -> None:
    # Wrap as a Calc string; doubled quotes inside body via escape.
    escaped = body.replace('"', '""')
    s = f'"{escaped}"'
    parsed = _parse_quoted_string(s, 0)
    assert parsed is not None
    code, end = parsed
    assert code == body
    assert 0 < end <= len(s)


@pytest.mark.verification
def test_parse_quoted_string_rejects_negative_start() -> None:
    """CrossHair found IndexError on start=-1; pre + body guard now reject negatives.

    With deal installed (dev venv), pre raises; under LibreOffice deal_shim the body
    returns None. Either way we must not IndexError.
    """
    expect_pre_or_body(lambda: _parse_quoted_string('""', -1), body_result=None)
    assert _parse_quoted_string('"x"', 0) == ("x", 3)
    if deal_pre_present(_parse_quoted_string):
        with pytest.raises(deal.PreContractError):
            _parse_quoted_string('"x"', DEAL_MAX_SOURCE + 1)


@pytest.mark.verification
def test_normalize_lo_preserves_semicolon_inside_quotes() -> None:
    raw = '=SUM("a;b"; C1)'
    out = normalize_lo_formula_for_parse(raw)
    assert '"a;b"' in out
    assert out.count(";") == 1  # only the one inside quotes
    assert ",C1)" in out.replace(" ", "")


@pytest.mark.verification
def test_normalize_lo_curly_and_semicolon() -> None:
    formula = '=PY(\u201cx=1\u201d; A1)'
    out = normalize_lo_formula_for_parse(formula)
    assert "\u201c" not in out and "\u201d" not in out
    assert "; A1)" not in out
    assert ",A1)" in out.replace(" ", "")


@pytest.mark.verification
def test_formula_edit_overflow_pre_fails_closed() -> None:
    if not deal_pre_present(PyFormula.compose):
        pytest.skip("@deal.pre stripped in release bundle")
    too_long = "x" * (DEAL_MAX_SOURCE + 1)
    # rebuild_* / sanitize / escape allow DEAL_MAX_SOURCE+256 slack (dtype=float growth).
    rebuild_too_long = "x" * (DEAL_MAX_SOURCE + 256 + 1)
    with pytest.raises(deal.PreContractError):
        PyFormula.compose(rebuild_too_long, [])
    with pytest.raises(deal.PreContractError):
        escape_code_for_formula(rebuild_too_long)
    with pytest.raises(deal.PreContractError):
        PyFormula("=PY(", "x", data_suffix=")").render(rebuild_too_long)
    with pytest.raises(deal.PreContractError):
        format_data_binding_display(too_long)
    with pytest.raises(deal.PreContractError):
        normalize_formula_string(too_long)
    with pytest.raises(deal.PreContractError):
        PyFormula.parse(too_long)
    with pytest.raises(deal.PreContractError):
        normalize_lo_formula_for_parse(too_long)
    with pytest.raises(deal.PreContractError):
        parse_data_binding_text(too_long)
    range_too_long = "A" * (DEAL_MAX_CELL_REF + 1)
    with pytest.raises(deal.PreContractError):
        format_py_data_range(range_too_long)
    with pytest.raises(deal.PreContractError):
        format_excel_data_range(range_too_long)
    too_many = ["A1"] * (DEAL_MAX_SHAPE_DIM + 1)
    with pytest.raises(deal.PreContractError):
        format_data_binding_text(too_many)
    with pytest.raises(deal.PreContractError):
        build_data_suffix(too_many)


@pytest.mark.verification
@given(suffix=_ASCII_BINDING)
@settings(max_examples=vhs_max_examples(50, 500), deadline=None)
def test_hypothesis_format_data_binding_display_invariants(suffix: str) -> None:
    res = format_data_binding_display(suffix)
    assert isinstance(res, str)
    if res:
        assert not res.startswith(";") and not res.startswith(",")
        # A trailing ")" is kept only when it closes a data argument such as ISBLANK(A1).
        assert not res.endswith(")") or unquoted_paren_excess(res) <= 0


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        (";A1:B10)", "A1:B10"),
        (";A1:A1;ISBLANK(A1))", "A1:A1;ISBLANK(A1)"),
        (";'Open ('.A1)", "'Open ('.A1"),
        (";ISBLANK('a)b'.A1))", "ISBLANK('a)b'.A1)"),
    ],
)
def test_format_data_binding_display_keeps_argument_parentheses(suffix: str, expected: str) -> None:
    assert format_data_binding_display(suffix) == expected


# CrossHair marked slow (excluded from default make test).
@pytest.mark.verification
@pytest.mark.slow
@pytest.mark.parametrize("target", _CROSSHAIR_TARGETS)
def test_crosshair_formula_edit_fqn_if_available(target: str) -> None:
    skip_if_release_build("scripts/ not in stripped release tree")
    crosshair_path = find_crosshair()
    if not crosshair_path:
        pytest.skip("CrossHair concolic execution engine is not installed.")
    from scripts.crosshair_stream import run_crosshair

    buf = io.StringIO()
    exit_code, _stats = run_crosshair(
        "check",
        ["-v", "--report_all", target],
        mode="check",
        raw=True,
        quiet=False,
        out=buf,
        timeout_sec=300,
    )
    combined = buf.getvalue().strip()
    print(f"CrossHair output ({target}):\n{combined}")
    errors = [line for line in combined.splitlines() if CROSSHAIR_ERROR_RE.search(line)]
    assert not errors, "CrossHair counterexamples found:\n" + "\n".join(errors)
    if exit_code == 2:
        pytest.fail(f"CrossHair internal error (exit 2):\n{combined}")
