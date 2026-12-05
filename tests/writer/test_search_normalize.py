# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Literal-search folding, normalization and LibreOffice regex escaping."""
import pytest

from plugin.writer.search_normalize import (
    DASH_CLASS,
    HORIZONTAL_SPACE_CLASS,
    SINGLE_QUOTE_CLASS,
    escape_for_lo_regex,
    normalize_search_string_for_find,
    plain_old_content_for_diff,
    prepare_old_content,
)


def test_match_modes_ladder():
    from plugin.writer.search_normalize import MatchMode, match_modes

    assert match_modes("Seller's", None) == [
        MatchMode(True, False),
        MatchMode(True, True),
        MatchMode(False, False),
        MatchMode(False, True),
    ]
    assert match_modes("Seller", None) == [MatchMode(True, False), MatchMode(False, False)]
    assert match_modes("\u2013", None) == [MatchMode(True, False), MatchMode(False, False)]
    assert match_modes("x", True) == [MatchMode(True, False)]


def test_normalize_search_string_collapses_nbsp():
    nbsp = "\u00a0"
    em_space = "\u2003"
    cjk_space = "\u3000"
    assert normalize_search_string_for_find("foo" + nbsp + nbsp + "bar") == "foo bar"
    assert normalize_search_string_for_find("foo" + em_space + cjk_space + "bar") == "foo bar"
    assert normalize_search_string_for_find("line1\nline2") == "line1\nline2"


def test_escape_for_lo_regex_expands_ascii_space_runs():
    assert escape_for_lo_regex("a  b", fold=True) == "a" + HORIZONTAL_SPACE_CLASS + "+" + "b"
    assert escape_for_lo_regex("hello world", fold=True) == "hello" + HORIZONTAL_SPACE_CLASS + "+" + "world"


@pytest.mark.parametrize("needle", ["one\ntwo", "one \n two"])
def test_escape_for_lo_regex_line_break_ignores_adjacent_spaces(needle):
    import re

    pattern = escape_for_lo_regex(needle, fold=False)
    for hay in ("one \n two", "one\ntwo", "one\u00a0\n\ttwo"):
        assert re.fullmatch(pattern, hay), hay
    assert not re.fullmatch(pattern, "one two")


@pytest.mark.parametrize("needle", ["one\n\ntwo", "one \n \n two"])
def test_escape_for_lo_regex_consecutive_line_breaks(needle):
    import re

    pattern = escape_for_lo_regex(needle, fold=False)
    for hay in ("one \n \n two", "one\n\ntwo", "one \n\t\ntwo"):
        assert re.fullmatch(pattern, hay), hay
    assert not re.fullmatch(pattern, "one \n two")


def test_escape_for_lo_regex_consecutive_line_breaks_share_one_space_quantifier():
    # Two adjacent optional-space quantifiers split a space run in many ways, so a near miss
    # against blank lines holding spaces would backtrack exponentially in ICU.
    pattern = escape_for_lo_regex("a \n \n b", fold=False)
    assert HORIZONTAL_SPACE_CLASS + "*" + HORIZONTAL_SPACE_CLASS + "*" not in pattern


def test_escape_for_lo_regex_normalizes_exotic_spaces_in_needle():
    nbsp = "\u00a0"
    # NBSP in needle is normalized to ASCII space, then expanded to the flex space class.
    assert escape_for_lo_regex("a" + nbsp + "b", fold=True) == "a" + HORIZONTAL_SPACE_CLASS + "+" + "b"


def test_escape_for_lo_regex_escapes_regex_metacharacters():
    assert escape_for_lo_regex("a.b", fold=True) == r"a\.b"
    assert escape_for_lo_regex("(test)", fold=True) == r"\(test\)"


def test_escape_for_lo_regex_quotes_and_dashes():
    assert escape_for_lo_regex("it's", fold=True) == escape_for_lo_regex("it’s", fold=True)
    assert SINGLE_QUOTE_CLASS in escape_for_lo_regex("it's", fold=True)
    assert DASH_CLASS in escape_for_lo_regex("a-b", fold=True)
    assert escape_for_lo_regex("\u2013", fold=False) == "\u2013"


def test_prepare_old_content_strips_tags_and_preserves_newlines():
    assert prepare_old_content("<p>Hello <b>World</b></p>") == "Hello World"
    assert prepare_old_content("<p>Hello</p><p>World</p>") == "Hello\nWorld"
    assert prepare_old_content("C:&#92;new&#92;table.txt") == "C:\\new\\table.txt"
    assert prepare_old_content("write &#x5c;(x\\) inline") == "write \\(x\\) inline"
    assert prepare_old_content(None) == ""
    assert prepare_old_content("   ") == ""


def test_prepare_old_content_strips_export_list_labels():
    from plugin.writer.search_normalize import prepare_old_content

    exported = (
        '<ol><li><p class="P1" style="margin-left:0cm;">'
        '<span class="Numbering_20_Symbols" style="display:block;float:left;min-width:0.7cm;">1.</span>'
        'Item one<span class="odfLiEnd"/>\xa0</p></li></ol>'
    )
    assert prepare_old_content(exported) == "Item one"


def test_normalize_and_prepare_keep_edge_spaces_and_strip_soft_hyphens():
    assert normalize_search_string_for_find(" of ") == " of "
    assert normalize_search_string_for_find("  \u202f: 10\u202f  ") == " : 10 "
    assert normalize_search_string_for_find("\n of \n") == " of "
    assert normalize_search_string_for_find("   \t\u00a0  ") == ""
    assert normalize_search_string_for_find("co\xadoperate KEY") == "cooperate KEY"
    assert normalize_search_string_for_find("\xad") == ""
    assert normalize_search_string_for_find("cafe\u0301 and") == "caf\xe9 and"
    assert prepare_old_content(" of ") == " of "
    assert prepare_old_content("KEY trail ") == "KEY trail "


def test_prepare_old_content_strips_export_annotation_spans():
    html = (
        '<p data-lo-style="Standard">The Buyer shall'
        '<span title="annotation" class="annotation_style_by_filter">'
        '<br/>[ANNOTATION:<br/><span title="dc:creator">BY \'Ana\'</span>'
        '<br/><span>NOTE: \'Check amount.\'</span>]</span>'
        ' pay the Price.</p>'
    )
    assert prepare_old_content(html) == "The Buyer shall pay the Price."


def test_prepare_old_content_annotation_only_keeps_newlines_and_edges():
    assert prepare_old_content('A\n<span title="annotation">note</span>B') == "A\nB"
    assert plain_old_content_for_diff('A\n<span title="annotation">note</span>B') == "A\nB"
    assert prepare_old_content('The Buyer shall <span title="annotation">x</span>') == "The Buyer shall "


def test_project_lenient_replacement_keeps_spaces_beside_line_break():
    from plugin.writer.search_normalize import project_lenient_replacement

    assert project_lenient_replacement("one \n two", "one\ntwo", "one\nTWO") == "one \n TWO"
    assert (
        project_lenient_replacement("\u201cone\u201d \n two", '"one"\ntwo', '"one"\nTWO')
        == "\u201cone\u201d \n TWO"
    )
    # Spaces written in old_content are an explicit part of the edit, so removing them wins.
    assert project_lenient_replacement("one \n two", "one \n two", "one\nTWO") == "one\nTWO"


def test_project_lenient_replacement_preserves_untouched_document_characters():
    from plugin.writer.search_normalize import project_lenient_replacement

    # Curly quotes and en dash preserved around changed word
    assert (
        project_lenient_replacement(
            "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021.",
            '"Supplier" means Acme\'s parent, 2020-2021.',
            '"Supplier" means Beta\'s parent, 2020-2021.',
        )
        == "\u201cSupplier\u201d means Beta\u2019s parent, 2020\u20132021."
    )
    # Identity on folded match leaves document text untouched
    assert (
        project_lenient_replacement(
            "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021.",
            '"Supplier" means Acme\'s parent, 2020-2021.',
            '"Supplier" means Acme\'s parent, 2020-2021.',
        )
        == "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021."
    )
    # Quotes around replaced word preserved
    assert project_lenient_replacement("\u201cSupplier\u201d", '"Supplier"', '"Vendor"') == "\u201cVendor\u201d"
    # NBSP, narrow NBSP, tabs, double spaces, case, soft hyphens preserved
    assert (
        project_lenient_replacement(
            "Pay 10\xa0km or 5\u202f% of it.",
            "Pay 10 km or 5 % of it.",
            "Pay 10 km or 6 % of it.",
        )
        == "Pay 10\xa0km or 6\u202f% of it."
    )
    assert project_lenient_replacement("Name:\tJohn Smith", "Name: John Smith", "Name: Jane Smith") == "Name:\tJane Smith"
    assert (
        project_lenient_replacement(
            "Rate:  5 percent  per year",
            "Rate: 5 percent per year",
            "Rate: 6 percent per year",
        )
        == "Rate:  6 percent  per year"
    )
    assert (
        project_lenient_replacement(
            "The SUPPLIER shall pay the Buyer.",
            "The Supplier shall pay the Buyer.",
            "The Supplier shall pay the Seller.",
        )
        == "The SUPPLIER shall pay the Seller."
    )
    # Replacing a case-folded word does not leak uppercase letters into the new word
    assert (
        project_lenient_replacement(
            "The SUPPLIER shall pay.",
            "The Supplier shall pay.",
            "The Vendor shall pay.",
        )
        == "The Vendor shall pay."
    )
    assert (
        project_lenient_replacement(
            "The con\xadtract and the docu\xadment are binding.",
            "The contract and the document are binding.",
            "The contract and the document are final.",
        )
        == "The con\xadtract and the docu\xadment are final."
    )
    # Explicit quote/space change in old_text -> new_text IS applied
    assert project_lenient_replacement("\u201cSupplier\u201d", "\u201cSupplier\u201d", '"Supplier"') == '"Supplier"'
    assert project_lenient_replacement("The \u201cSupplier\u201d  paid", 'The "Supplier"  paid', 'The "Supplier" paid') == "The \u201cSupplier\u201d paid"


@pytest.mark.parametrize(
    ("doc_text", "old_text", "new_text", "expected"),
    [
        # Deletions: take one separating space, never glue surrounding words together
        (" paragrafo ", " paragrafo ", "", " "),
        (" paragrafo", " paragrafo", "", ""),
        ("paragrafo ", "paragrafo ", "", ""),
        (" x ", " x ", " ", " "),
        ("\u202fparagrafo\u202f", " paragrafo ", "", "\u202f"),
        # Replacements: edge spaces on old_text alone act as match context
        (" paragrafo inteiro", " paragrafo inteiro", " inteiro", " inteiro"),
        ("Primeiro ", "Primeiro ", "Um", "Um "),
        (" is ", " is ", "was", " was "),
        (" is ", " is ", " was ", " was "),
        ("\u202f: 10\u202f", " : 10 ", ": 12", "\u202f: 12\u202f"),
        ("foo", "foo", " bar", " bar"),
        # Symbol replaced with space stays a replacement
        ("_", "_", " ", " "),
        ("x", "x", "", ""),
    ],
)
def test_project_lenient_replacement_edge_space_context(doc_text, old_text, new_text, expected):
    from plugin.writer.search_normalize import project_lenient_replacement

    assert project_lenient_replacement(doc_text, old_text, new_text) == expected
