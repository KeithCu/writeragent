# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.



import pytest

from plugin.calc.address_utils import match_known_sheet_prefix, split_sheet_prefix_with_names


def test_address_utils():
    from plugin.calc.address_utils import (
        column_to_index,
        format_address,
        format_range,
        index_to_column,
        parse_address,
        parse_range_string,
        split_sheet_prefix,
    )

    assert column_to_index("A") == 0
    assert column_to_index("AA") == 26
    assert column_to_index("ZZZ") == 18277
    assert index_to_column(0) == "A"
    assert index_to_column(26) == "AA"
    assert index_to_column(18277) == "ZZZ"
    assert parse_address("A1") == (0, 0)
    assert parse_address("B10") == (1, 9)
    assert format_address(0, 0) == "A1"
    assert format_address(18277, 0) == "ZZZ1"

    # format_range
    assert format_range(0, 0, 1, 2) == "A1:B3"
    assert format_range(0, 0, 0, 0, collapse_single=False) == "A1:A1"
    assert format_range(0, 0, 0, 0, collapse_single=True) == "A1"

    try:
        import deal
        pre_err = (ValueError, deal.PreContractError)
    except Exception:
        pre_err = (ValueError,)

    assert parse_address("AA100") == (26, 99)

    # 18278 is past ZZZ; @deal.pre raises when the decorator is still on
    # the function. After make release strip, the body still formats AAAA.
    from tests.harness.strip_bundle import deal_pre_present

    if deal_pre_present(index_to_column):
        with pytest.raises(pre_err):
            index_to_column(18278)
        with pytest.raises(pre_err):
            format_address(18278, 0)

    assert parse_range_string("A1:B2") == ((0, 0), (1, 1))
    assert parse_range_string("C3") == ((2, 2), (2, 2))

    # Sheet-qualified refs: split keeps sheet case; parse rejects leftover prefixes.
    assert split_sheet_prefix("Sheet1.A1:C5") == ("Sheet1", "A1:C5")
    assert split_sheet_prefix("'Data Sheet'!B2") == ("Data Sheet", "B2")
    assert split_sheet_prefix("Summary.D4:D6") == ("Summary", "D4:D6")
    assert split_sheet_prefix("A1:C5") == (None, "A1:C5")
    # Doubled apostrophe is one apostrophe. An undoubled quote is not a prefix.
    assert split_sheet_prefix("'O''Brien'.C5:D6") == ("O'Brien", "C5:D6")
    assert split_sheet_prefix("'O''Brien'!C5") == ("O'Brien", "C5")
    assert split_sheet_prefix("'Q1 Sales''s'.A1:B2") == ("Q1 Sales's", "A1:B2")
    assert split_sheet_prefix("''''.A1") == ("'", "A1")
    assert split_sheet_prefix("'O'Brien'.C5:D6") == (None, "'O'Brien'.C5:D6")
    names = ("Sheet1", "Bob's list")
    assert match_known_sheet_prefix("Bob's list.B1", names) == ("Bob's list", "B1")
    assert match_known_sheet_prefix("'Bob's list'.B1", names) == ("Bob's list", "B1")
    assert match_known_sheet_prefix("Bob's list!B1", names) == ("Bob's list", "B1")
    assert match_known_sheet_prefix("$Bob's list.B1", names) == ("Bob's list", "B1")
    assert match_known_sheet_prefix("Q1", ("Q1",)) is None
    assert match_known_sheet_prefix("Other.B1", names) is None
    assert match_known_sheet_prefix("Bob's list.B1", ("Bob's", "Bob's list")) == ("Bob's list", "B1")
    known = ("Sheet1", "Bob's list", "v1.2")
    assert split_sheet_prefix_with_names("Bob's list.B1", known) == ("Bob's list", "B1")
    assert split_sheet_prefix_with_names("'Bob's list'.B1", known) == ("Bob's list", "B1")
    assert split_sheet_prefix_with_names("v1.2.B1", known) == ("v1.2", "B1")
    assert split_sheet_prefix_with_names("Sheet1.A1:Sheet1.B5", known) == ("Sheet1", "A1:B5")
    assert split_sheet_prefix_with_names("v1.2.A1:v1.2.B5", known) == ("v1.2", "A1:B5")
    assert split_sheet_prefix_with_names("Bob's list.A1:Bob's list.B5", known) == ("Bob's list", "A1:B5")
    assert split_sheet_prefix_with_names("Nope.B2", known) == ("Nope", "B2")
    assert parse_range_string(split_sheet_prefix("Sheet1.A1:C5")[1]) == ((0, 0), (2, 4))

    try:
        parse_address("Sheet1.A1")
        assert False, "Expected ValueError for sheet-qualified address"
    except ValueError as e:
        assert "names a sheet" in str(e)
        assert "Summary" not in str(e)  # must not uppercase unrelated names
        assert "Sheet1" in str(e)

    try:
        parse_range_string("'Sheet One'!A1:B2")
        assert False, "Expected ValueError for sheet-qualified range"
    except ValueError as e:
        assert "Sheet One" in str(e)

    # Absolute cell and range references with $
    assert parse_address("$C$3") == (2, 2)
    assert parse_address("A$1") == (0, 0)
    assert parse_range_string("$A$1:$B$2") == ((0, 0), (1, 1))
    assert parse_range_string("A$1:B$2") == ((0, 0), (1, 1))

    assert split_sheet_prefix("$Sheet1.$A$1:$B$2") == ("Sheet1", "$A$1:$B$2")
    assert split_sheet_prefix("'$Prices'.$A$1") == ("$Prices", "$A$1")
    assert split_sheet_prefix("$'Data Sheet'.$A$1") == ("Data Sheet", "$A$1")
    for whole_col in ("A:A", "1:1"):
        with pytest.raises(ValueError):
            parse_range_string(whole_col)
    assert parse_range_string(split_sheet_prefix("Sheet1.$A$1:$B$2")[1]) == ((0, 0), (1, 1))

    from plugin.calc.address_utils import split_sheet_and_name

    assert split_sheet_and_name("Summary.B3", None) == ("B3", "Summary")
    assert split_sheet_and_name("Summary.B3", "summary") == ("B3", "Summary")
    with pytest.raises(ValueError) as excinfo:
        split_sheet_and_name("Summary.B3", "Other")
    assert "Summary" in str(excinfo.value)
    assert "Other" in str(excinfo.value)


def test_quote_sheet_name_and_qualify_a1():
    from plugin.calc.address_utils import qualify_a1, quote_sheet_name, split_sheet_prefix

    assert quote_sheet_name("Sheet1") == "Sheet1"
    assert quote_sheet_name("2024") == "'2024'"
    assert quote_sheet_name("Q1-Sales") == "'Q1-Sales'"
    assert quote_sheet_name("O'Brien") == "'O''Brien'"
    assert quote_sheet_name("Q1.Sales") == "'Q1.Sales'"
    assert quote_sheet_name("Foo!Bar") == "'Foo!Bar'"
    assert quote_sheet_name("Data Sheet") == "'Data Sheet'"

    assert qualify_a1("Sheet1", "A1") == "Sheet1.A1"
    assert qualify_a1("2024", "B2") == "'2024'.B2"
    assert qualify_a1("Q1-Sales", "C3") == "'Q1-Sales'.C3"
    assert qualify_a1("O'Brien", "D4") == "'O''Brien'.D4"
    assert qualify_a1("Q1.Sales", "E5") == "'Q1.Sales'.E5"
    assert qualify_a1("Foo!Bar", "F6") == "'Foo!Bar'.F6"

    assert quote_sheet_name("$Prices") == "'$Prices'"
    assert qualify_a1("$Prices", "A1") == "'$Prices'.A1"
    for name in (
        "Prices",
        "$Prices",
        "2024",
        "Q1-2026",
        "Data Sheet",
        "O'Brien",
        "Q1.Sales",
        "Foo!Bar",
        "Plan_B",
        "Ünïcode",
        "Cafe\u0301",
    ):
        assert split_sheet_prefix(qualify_a1(name, "A1")) == (name, "A1")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("", ""),
        ("Sheet1", "Sheet1"),
        ("Plan_B", "Plan_B"),
        ("_x", "_x"),
        ("x_1", "x_1"),
        ("Ünïcode", "Ünïcode"),
        ("Cafe\u0301", "Cafe\u0301"),
        ("日本", "日本"),
        ("हिन्दी", "हिन्दी"),
        ("XⅫ", "XⅫ"),
        ("x²", "x²"),
        ("2024", "'2024'"),
        ("Q1-2026", "'Q1-2026'"),
        ("Q1-Sales", "'Q1-Sales'"),
        ("A+B", "'A+B'"),
        ("a(b)", "'a(b)'"),
        ("x‿y", "'x‿y'"),
        ("ⅫX", "'ⅫX'"),
        ("2024 Budget", "'2024 Budget'"),
        ("v1.2", "'v1.2'"),
        ("User's Data", "'User''s Data'"),
        ("Important!", "'Important!'"),
        ("$Prices", "'$Prices'"),
    ],
)
def test_quote_sheet_name_matches_calc_formula_quoting(name: str, expected: str):
    """Bare only when Calc's formula parser treats the name as an identifier."""
    from plugin.calc.address_utils import quote_sheet_name

    assert quote_sheet_name(name) == expected


def test_format_range_and_format_range_address():
    from types import SimpleNamespace
    from plugin.calc.address_utils import format_range, format_range_address

    assert format_range(0, 0, 1, 1) == "A1:B2"
    assert format_range(0, 0, 0, 0) == "A1:A1"
    assert format_range(0, 0, 0, 0, collapse_single=True) == "A1"
    assert format_range(0, 0, 1, 1, collapse_single=True) == "A1:B2"

    addr = SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=1, EndRow=1)
    assert format_range_address(addr) == "A1:B2"

    single_cell_addr = SimpleNamespace(StartColumn=2, StartRow=3, EndColumn=2, EndRow=3)
    assert format_range_address(single_cell_addr) == "C4:C4"
    assert format_range_address(single_cell_addr, collapse_single=True) == "C4"


def test_a1_cell_re_skips_function_and_sheet_names():
    from plugin.calc.address_utils import A1_CELL_RE
    assert A1_CELL_RE.findall("=LOG10(A1)+ATAN2(B2,C3)") == [("A", "1"), ("B", "2"), ("C", "3")]
    assert A1_CELL_RE.findall("=Sheet1.A1") == [("A", "1")]
    assert A1_CELL_RE.findall("=SUMX2MY2(A1:A5)") == [("A", "1"), ("A", "5")]
    assert A1_CELL_RE.findall("$A$1:$B$2") == [("A", "1"), ("B", "2")]
    assert A1_CELL_RE.findall("=SUM($A$1:B2)+C3") == [("A", "1"), ("B", "2"), ("C", "3")]
    assert A1_CELL_RE.findall("=SALES2024") == []
    assert A1_CELL_RE.findall("=a1+b2") == [("a", "1"), ("b", "2")]
    assert A1_CELL_RE.findall("=SUM(Q1_Sales)+B3") == [("B", "3")]
    assert A1_CELL_RE.findall("=SUM(Año2)+B3") == [("B", "3")]
    assert A1_CELL_RE.findall("=SUM(Größe1)+B3") == [("B", "3")]


def test_parse_address_rejects_rows_past_calc_max():
    from plugin.calc.address_utils import MAX_ROW, parse_address, parse_range_string
    assert parse_address("A1048576") == (0, MAX_ROW)
    with pytest.raises(ValueError, match="1048577"):
        parse_address("A1048577")
    with pytest.raises(ValueError, match="1048577"):
        parse_range_string("A1:A1048577")


def test_parse_address_rejects_misplaced_dollar_signs():
    from plugin.calc.address_utils import parse_address, parse_range_string
    for bad in ("A$1$", "A$B$1", "$A1$", "A1$B"):
        with pytest.raises(ValueError):
            parse_address(bad)
    assert parse_address("$A$1") == (0, 0)
    assert parse_address("A$1") == (0, 0)
    assert parse_address("$A1") == (0, 0)
    assert parse_range_string("$A$1:$B$2") == ((0, 0), (1, 1))
    assert parse_range_string("A$1:B$2") == ((0, 0), (1, 1))


def test_canonical():
    from plugin.calc.address_utils import canonical

    assert canonical("a1") == "A1"
    assert canonical("$A$1") == "A1"
    assert canonical("$h$4") == "H4"
    assert canonical("$a$1:$b$2") == "A1:B2"
    assert canonical("Sheet1.$a$1") == "Sheet1.A1"
    assert canonical("sheet1.a1") == "sheet1.A1"
    assert canonical("'My Sheet'!$A$1") == "'My Sheet'!A1"
    assert canonical("'O''Brien'.a1") == "'O''Brien'.A1"
    assert canonical("$'My Sheet'.$A$1") == "'My Sheet'.A1"
    assert canonical("$Sheet1.$A$1") == "Sheet1.A1"
    assert canonical("Sheet1!$a$1") == "Sheet1!A1"
    assert canonical("'Sheet1'.a1") == "'Sheet1'.A1"
    assert canonical("") == ""


def test_canonical_key():
    from plugin.calc.address_utils import canonical_key

    assert canonical_key("a1") == "A1"
    assert canonical_key("$A$1") == "A1"
    assert canonical_key("$h$4") == "H4"
    assert canonical_key("$a$1:$b$2") == "A1:B2"
    assert canonical_key("Sheet1.$a$1") == "sheet1.A1"
    assert canonical_key("sheet1.a1") == "sheet1.A1"
    assert canonical_key("SHEET1.A1") == "sheet1.A1"
    assert canonical_key("'My Sheet'!$A$1") == "'my sheet'!A1"
    assert canonical_key("'MY SHEET'!A1") == "'my sheet'!A1"
    assert canonical_key("'My Sheet'.A1") == "'my sheet'.A1"
    assert canonical_key("'MY SHEET'.A1") == "'my sheet'.A1"
    assert canonical_key("'O''Brien'.a1") == "'o''brien'.A1"
    assert canonical_key("'O''BRIEN'.A1") == "'o''brien'.A1"
    assert canonical_key("$'My Sheet'.$A$1") == "'my sheet'.A1"
    assert canonical_key("$Sheet1.$A$1") == "sheet1.A1"
    assert canonical_key("Sheet1!$a$1") == "sheet1!A1"
    assert canonical_key("'SHEET1'!a1") == "'sheet1'!A1"
    assert canonical_key("") == ""


def test_is_cell_token():
    from plugin.calc.address_utils import is_cell_token

    for valid in ("A1", "a1", "$A$1", "$a$1", "A$1", "$A1", "XFD1048576"):
        assert is_cell_token(valid), f"{valid} should be valid cell token"

    for invalid in (
        "XFE1",
        "ZZZ1",
        "A0",
        "A1048577",
        "Sales2024",
        "Table1",
        "A1:B2",
        "Sheet1.A1",
        "",
        None,
        "A$1$",
        "R1C1",
        "TaxRate",
    ):
        assert not is_cell_token(invalid), f"{invalid} should not be valid cell token"


def test_local_a1():
    from plugin.calc.address_utils import local_a1

    assert local_a1("A1") == "A1"
    assert local_a1("$A$1") == "A1"
    assert local_a1("Sheet1.A1") == "A1"
    assert local_a1("Sheet1.$B$2") == "B2"
    assert local_a1("'My Sheet'!$C$3") == "C3"


def test_parse_local():
    from plugin.calc.address_utils import parse_local

    assert parse_local("Sheet1.A1") == (0, 0)
    assert parse_local("$B$2") == (1, 1)
    assert parse_local("invalid") is None
    assert parse_local("A0") is None


def test_split_axis():
    from plugin.calc.address_utils import split_axis

    assert split_axis("A:B") == ("col", "A", "B")
    assert split_axis("F:F") == ("col", "F", "F")
    assert split_axis("1:10") == ("row", "1", "10")
    assert split_axis("$A:$B") == ("col", "A", "B")
    assert split_axis("A1:B2") is None
    assert split_axis("invalid") is None
