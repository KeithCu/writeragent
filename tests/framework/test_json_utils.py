"""safe_json_loads fallback stages log a name, never the payload."""

import json
from unittest.mock import MagicMock

from plugin.framework.json_utils import safe_json_loads, safe_python_literal_eval
import pytest


@pytest.mark.parametrize(
    ("payload", "expected_val", "stage"),
    [
        pytest.param("{'key': 'secret-literal'}", "secret-literal", "literal_eval", id="literal_eval_logs_stage_name_not_payload"),
        pytest.param('{"key": "secret-repaired"', "secret-repaired", "json_repair", id="repaired_json_logs_stage_name_not_payload"),
    ],
)
def test_fallback_stage_logs_stage_name_not_payload(
    monkeypatch: pytest.MonkeyPatch, payload: str, expected_val: str, stage: str
) -> None:
    # Release bundles strip log.debug; skip this assertion there.
    from tests.harness.strip_bundle import skip_if_release_build

    skip_if_release_build("log.debug stripped in release bundle")
    import plugin.framework.json_utils as json_utils

    mock_log = MagicMock()
    monkeypatch.setattr(json_utils, "log", mock_log)
    assert safe_json_loads(payload) == {"key": expected_val}
    mock_log.debug.assert_called_once()
    args = mock_log.debug.call_args[0]
    assert stage in args
    joined = " ".join(str(part) for part in args)
    assert expected_val not in joined
    assert payload not in joined

def test_strict_json_does_not_log_a_stage(monkeypatch) -> None:
    import plugin.framework.json_utils as json_utils

    mock_log = MagicMock()
    monkeypatch.setattr(json_utils, "log", mock_log)
    assert safe_json_loads('{"key": "plain"}') == {"key": "plain"}
    mock_log.debug.assert_not_called()


def test_safe_json_loads_long_malformed_returns_default() -> None:
    """A body over DEAL_MAX_SOURCE must not raise deal.PreContractError."""
    from plugin.framework.deal_shim import DEAL_MAX_SOURCE

    filler = "x" * (DEAL_MAX_SOURCE + 1)
    payload = '{"a": ' + filler
    # Pytest pre is total, so json_repair closes the string the same way a
    # stripped release bundle does. PreContractError must not escape.
    assert safe_json_loads(payload, default="SENTINEL") == {"a": filler}


def test_safe_json_loads_long_valid_json() -> None:
    import json

    payload = json.dumps({"a": "x" * 9000})
    assert safe_json_loads(payload) == {"a": "x" * 9000}


def test_safe_json_loads_keeps_json_escapes_that_look_like_latex() -> None:
    """A dotted abbreviation is a newline, not the short LaTeX command.

    ``\\ne`` inside ``\\ne.g.`` must decode as a newline, not double the escape.
    The same word-boundary rule applies to ``\\ni.e.`` and to newlines already
    in the text.
    """
    assert safe_json_loads('{"x": "line\\ne.g. more"}') == {"x": "line\ne.g. more"}
    assert safe_json_loads('{"x": "see\\ni.e. more"}') == {"x": "see\ni.e. more"}
    assert safe_json_loads('{"x": "the\\nu.s. flag"}') == {"x": "the\nu.s. flag"}
    assert safe_json_loads('{"x": "line' + "\n" + 'e.g. more"}') == {"x": "line\ne.g. more"}


def test_safe_json_loads_keeps_line_breaks_before_one_letter_words() -> None:
    """A newline or tab plus a letter or short word is ordinary text, not LaTeX.

    ``\\ni``, ``\\nu``, and ``\\ne`` in valid JSON are a line break and the
    next token. The same clash appears when the newline is already in the
    payload, which the control-character pass must also leave alone.
    """
    code = "total = 0\ni = 0\nwhile i < 5:\n    total += i\n    i += 1\nresult = total"
    assert safe_json_loads(json.dumps({"code": code})) == {"code": code}
    svd = "import numpy as np\ndata = np.eye(3)\nu, s, vt = np.linalg.svd(data)"
    assert safe_json_loads(json.dumps({"code": svd})) == {"code": svd}
    verse = "Sempre caro mi fu quest'ermo colle,\ne questa siepe"
    assert safe_json_loads(json.dumps({"text": verse})) == {"text": verse}
    assert safe_json_loads('{"code": "total = 0\ni = 0"}') == {"code": "total = 0\ni = 0"}
    tabbed = "cols\nan\top"
    assert safe_json_loads(json.dumps({"text": tabbed})) == {"text": tabbed}


def test_safe_json_loads_repairs_ambiguous_latex_when_string_looks_like_math() -> None:
    """Short clash commands still become LaTeX when the string shows math."""
    assert safe_json_loads(r'{"a": "$a \ne b$"}') == {"a": "$a \\ne b$"}
    assert safe_json_loads(r'{"a": "x \to y"}') == {"a": "x \\to y"}
    assert safe_json_loads(r'{"a": "\nu = 3 \times 10^4"}') == {"a": "\\nu = 3 \\times 10^4"}
    assert safe_json_loads(r'{"a": "a \neq b"}') == {"a": "a \\neq b"}
    assert safe_json_loads(r'{"a": "$a\neq b$"}') == {"a": "$a\\neq b$"}
    assert safe_json_loads(r'{"a": "$\nuπ$"}') == {"a": "$\\nuπ$"}
    assert safe_json_loads(r'{"a": "$x\neπ$"}') == {"a": "$x\\neπ$"}
    assert safe_json_loads(r'{"a": "$$a\ne b$$"}') == {"a": "$$a\\ne b$$"}
    assert safe_json_loads(r'{"a": "$$\nu = 1$$"}') == {"a": "$$\\nu = 1$$"}
    assert safe_json_loads(r'{"a": "$$\n\nu = 1\n$$"}') == {"a": "$$\n\\nu = 1\n$$"}
    assert safe_json_loads(r'{"a": "\\(a\ne b\\)"}') == {"a": "\\(a\\ne b\\)"}
    assert safe_json_loads(r'{"a": "\\[a\ne b\\]"}') == {"a": "\\[a\\ne b\\]"}
    assert safe_json_loads(r'{"a": "\frac{a}{b}\neq c"}') == {"a": "\\frac{a}{b}\\neq c"}
    assert safe_json_loads(r'{"a": "Cost is $5. $a\ne b$"}') == {"a": "Cost is $5. $a\\ne b$"}
    assert safe_json_loads(r'{"a": "Cost is $5. $$a\ne b$$"}') == {"a": "Cost is $5. $$a\\ne b$$"}
    # Silent-corruption pass when the outer decoder already turned \n into a newline.
    assert safe_json_loads('{"a": "$a\neq b$"}') == {"a": "$a\\neq b$"}
    assert safe_json_loads('{"a": "$\nu = 1$"}') == {"a": "$\\nu = 1$"}
    assert safe_json_loads('{"a": "$$\nu = 1$$"}') == {"a": "$$\\nu = 1$$"}


def test_safe_json_loads_ignores_lone_dollar_and_outside_dollar_math() -> None:
    """A lone ``$``, price pairs, empty ``$$``, or text outside ``$...$`` is not math."""
    lone_price = 'cost = "$5"\ni = 0'
    assert safe_json_loads(json.dumps({"code": lone_price})) == {"code": lone_price}
    assert safe_json_loads('{"code": "cost = \\"$5\\"\ni = 0"}') == {"code": lone_price}

    two_prices = 'cost = "$5"\nprice = "$10"\ni = 0'
    assert safe_json_loads(json.dumps({"code": two_prices})) == {"code": two_prices}

    two_dollar_strings = 'cost = "$5"\ni = 0\nlabel = "$" + str(i)'
    assert safe_json_loads(json.dumps({"code": two_dollar_strings})) == {"code": two_dollar_strings}

    shell_vars = 'echo "$HOME"\ni=0\necho "$i"'
    assert safe_json_loads(json.dumps({"code": shell_vars})) == {"code": shell_vars}

    regex_anchors = 'a = re.compile("^x$")\ni = 0\nb = re.compile("^y$")'
    assert safe_json_loads(json.dumps({"code": regex_anchors})) == {"code": regex_anchors}

    assert safe_json_loads(json.dumps({"code": 'tag = "$$"\ni = 0'})) == {"code": 'tag = "$$"\ni = 0'}
    assert safe_json_loads(json.dumps({"code": 'other = "$$$$"\ne = 1'})) == {"code": 'other = "$$$$"\ne = 1'}

    outside_math = "See $x = 1$.\ni = 0"
    assert safe_json_loads(json.dumps({"text": outside_math})) == {"text": outside_math}

    price_then_math = "Cost is $5.\ni = 0\nSee $x$"
    assert safe_json_loads(json.dumps({"text": price_then_math})) == {"text": price_then_math}


def test_safe_json_loads_ignores_escaped_dollars_as_math_delimiters() -> None:
    """JSON-escaped LaTeX dollars (``\\\\$``) never open or close math spans."""
    # Escaped currency inside real paired math keeps `\ne` intact.
    assert safe_json_loads(r'{"a":"$\\$5\ne\\$10$"}') == {"a": "$\\$5\\ne\\$10$"}
    # Escaped currency with no outer math pair leaves `\ne` as a newline.
    assert safe_json_loads(r'{"a":"cost is \\$5\ne\\$10"}') == {"a": "cost is \\$5\ne\\$10"}
    assert safe_json_loads(r'{"a":"cost is \\$x\ne y\\$"}') == {"a": "cost is \\$x\ne y\\$"}
    # Plain currency without backslashes also leaves `\ne` as a newline.
    assert safe_json_loads(r'{"a":"cost is $5\ne$10"}') == {"a": "cost is $5\ne$10"}
    # Escaped dollars inside display math and before a lone `$` do not close early.
    assert safe_json_loads(r'{"a":"$$\\$5\ne\\$10$$"}') == {"a": "$$\\$5\\ne\\$10$$"}
    assert safe_json_loads(r'{"a":"$$x\ne y\\$$"}') == {"a": "$$x\ne y\\$$"}
    # Normal paired math and a JSON-encoded LaTeX line break (`\\\\$`) still pair.
    assert safe_json_loads(r'{"a":"$a\ne b$"}') == {"a": "$a\\ne b$"}
    assert safe_json_loads(r'{"a":"$a\ne b\\\\$"}') == {"a": "$a\\ne b\\\\$"}
    assert safe_json_loads(r'{"a":"$a\\\\$\ne b"}') == {"a": "$a\\\\$\ne b"}
    # Run of 6 backslashes decodes to `\\` + `\$`, so the dollar stays escaped.
    assert safe_json_loads(r'{"a":"$a\ne b\\\\\\$ c\ne d$"}') == {"a": "$a\\ne b\\\\\\$ c\\ne d$"}
    # Single-quoted payload and invalid-JSON single backslash `\$` (via literal_eval).
    assert safe_json_loads(r"{'a': '$\\$5\ne\\$10$'}") == {"a": "$\\$5\\ne\\$10$"}
    assert safe_json_loads(r'{"a":"$\$5\ne\$10$"}') == {"a": "$\\$5\\ne\\$10$"}
    # Silent-corruption pass when the outer decoder already turned `\n` into a newline.
    assert safe_json_loads('{"a":"$\\\\$5\ne\\\\$10$"}') == {"a": "$\\$5\\ne\\$10$"}


def test_safe_json_loads_scopes_dollar_math_in_single_quoted_payloads() -> None:
    """A ``$`` or math span in one single-quoted arg does not rewrite another."""
    assert safe_json_loads("{'price': '$5', 'code': 'total = 0\\ni = 0'}") == {
        "price": "$5",
        "code": "total = 0\ni = 0",
    }
    assert safe_json_loads("{'formula': '$a + b$', 'code': 'total = 0\\ni = 0'}") == {
        "formula": "$a + b$",
        "code": "total = 0\ni = 0",
    }
    assert safe_json_loads("{'formula': '$a\\ne b$', 'code': 'total = 0\\ni = 0'}") == {
        "formula": "$a\\ne b$",
        "code": "total = 0\ni = 0",
    }
    assert safe_json_loads("{'code': 'cost = \"$5\"\\ni = 0'}") == {
        "code": 'cost = "$5"\ni = 0',
    }
    assert safe_json_loads("{'price': '$x', 'code': 'total = 0\\ni = 0', 'note': 'y$'}") == {
        "price": "$x",
        "code": "total = 0\ni = 0",
        "note": "y$",
    }
    assert safe_json_loads(
        'Here\'s the call: {"formula": "\\frac{a}{b}", "code": "total = 0\\ni = 0"}'
    ) == {
        "formula": "\\frac{a}{b}",
        "code": "total = 0\ni = 0",
    }


def test_safe_json_loads_keeps_ordinary_breaks_that_look_like_short_latex() -> None:
    """A doubled backslash, a dict brace, `eq`, HTML, or escaped Unicode is not math."""
    strlit = 'print("a\\n")\ni = 0\nprint(i)'
    assert safe_json_loads(json.dumps({"code": strlit})) == {"code": strlit}
    dict_line = 'd = {"a": 1}\ni = 0\nprint(i)'
    assert safe_json_loads(json.dumps({"code": dict_line})) == {"code": dict_line}
    sympy_eq = 'import sympy as sp\nx = sp.symbols("x")\neq = sp.Eq(x**2, 4)\nresult = sp.solve(eq, x)'
    assert safe_json_loads(json.dumps({"code": sympy_eq})) == {"code": sympy_eq}
    html_br = "<p>quest'ermo colle,<br>\ne questa siepe</p>"
    assert safe_json_loads(json.dumps({"text": html_br})) == {"text": html_br}
    emoji = "Ciao \U0001F600, colle,\ne questa siepe"
    assert safe_json_loads(json.dumps({"text": emoji})) == {"text": emoji}


def test_safe_json_loads_keeps_bm_as_latex() -> None:
    """``\\bm`` is a backspace clash only by the first letter; it stays LaTeX."""
    assert safe_json_loads(r'{"a": "(\bm{v})"}') == {"a": "(\\bm{v})"}


def test_safe_json_loads_repairs_bfnrt_latex_clash_commands() -> None:
    """Commands that start with a JSON escape are doubled before loads.

    LaTeX commands that start with a JSON escape (``\\nabla``, ``\\times``, …)
    must be doubled before ``json.loads``. Otherwise loads emits a control
    character and later repair steps never run.
    """
    assert safe_json_loads('{"a": "\\nabla x"}') == {"a": "\\nabla x"}
    assert safe_json_loads('{"a": "\\times"}') == {"a": "\\times"}
    assert safe_json_loads('{"a": "\\frac{1}{2}"}') == {"a": "\\frac{1}{2}"}
    assert safe_json_loads('{"a": "\\beta"}') == {"a": "\\beta"}
    assert safe_json_loads('{"a": "\\not"}') == {"a": "\\not"}
    assert safe_json_loads('{"a": "\\right"}') == {"a": "\\right"}
    assert safe_json_loads('{"a": "\\alpha"}') == {"a": "\\alpha"}
    # A command that is already escaped must not be doubled again.
    assert safe_json_loads('{"a": "\\\\nabla"}') == {"a": "\\nabla"}


def test_safe_json_loads_repairs_latex_clash_before_subscript_or_digit() -> None:
    """A clash command followed by ``_`` or a digit keeps its backslash.

    ``_LATEX_CLASH_RE`` must match clash commands before ``_`` or digits
    (word characters after ``\\b``). Without that, ``json.loads`` turns
    ``\\beta_i`` into a control character plus ``eta_i``.
    """
    cases = {
        r'{"x": "\alpha_1"}': "\\alpha_1",
        r'{"x": "\beta_i"}': "\\beta_i",
        r'{"x": "\theta_1"}': "\\theta_1",
        r'{"x": "\nabla_1"}': "\\nabla_1",
        r'{"x": "\frac_1"}': "\\frac_1",
        r'{"x": "\times2"}': "\\times2",
        r'{"x": "\alpha x"}': "\\alpha x",
        r'{"x": "\alpha^2"}': "\\alpha^2",
        r'{"x": "\frac{1}{2}"}': "\\frac{1}{2}",
    }
    for raw, expected in cases.items():
        assert safe_json_loads(raw) == {"x": expected}
    # Already escaped: one backslash in the value, not a second doubling.
    assert safe_json_loads(r'{"x": "\\alpha_1"}') == {"x": "\\alpha_1"}
    # ``\alphax`` is not ``\alpha``. literal_eval keeps the bell from ``\a``.
    assert safe_json_loads(r'{"x": "\alphax"}') == {"x": "\alphax"}


class TestSafeJsonLoads:
    def test_safe_json_loads_valid(self):
        assert safe_json_loads('{"key": "value"}') == {"key": "value"}
        assert safe_json_loads("[1, 2, 3]") == [1, 2, 3]
        assert safe_json_loads('"string"') == "string"
        assert safe_json_loads("123") == 123

    def test_safe_json_loads_repair_truncated(self):
        assert safe_json_loads('{"key": "value"') == {"key": "value"}
        assert safe_json_loads("[1, 2") == [1, 2]
        assert safe_json_loads('{"a": {"b": 1') == {"a": {"b": 1}}

    def test_safe_json_loads_repair_trailing_comma(self):
        assert safe_json_loads('{"key": "value",}') == {"key": "value"}
        assert safe_json_loads("[1, 2, ]") == [1, 2]

    def test_safe_json_loads_literal_eval(self):
        assert safe_json_loads("{'key': 'value'}") == {"key": "value"}
        assert safe_json_loads("[True, False, None]") == [True, False, None]

    def test_safe_json_loads_invalid(self):
        assert safe_json_loads("not json at all") is None
        assert safe_json_loads("<<< completely broken garbage >>>") is None

    def test_safe_json_loads_empty_whitespace_and_bytes(self):
        assert safe_json_loads("", default=42) == 42
        assert safe_json_loads("   \n\t", default=42) == 42
        assert safe_json_loads(b"", default=7) == 7

    def test_safe_json_loads_wrong_type(self):
        assert safe_json_loads(None) is None
        assert safe_json_loads(123) is None
        assert safe_json_loads({"not": "a string"}) is None

    def test_safe_json_loads_null_eval(self):
        assert safe_json_loads("null") is None
        assert safe_json_loads("null", default={}) is None

    def test_safe_json_loads_custom_default(self):
        assert safe_json_loads("invalid", default={"error": True}) == {"error": True}
        assert safe_json_loads(None, default="default") == "default"

    def test_safe_json_loads_silent_latex_corruption(self):
        corrupted_json = '{"content": "\nabla \times \x0crac{1}{c}"}'
        repaired = safe_json_loads(corrupted_json)
        assert repaired == {"content": "\\nabla \\times \\frac{1}{c}"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("True", True),
        ("None", None),
        ("'hi'", "hi"),
        ("{'a': 0x10}", {"a": 16}),
    ],
)
def test_python_literals_parse_in_the_literal_eval_stage(text: str, expected: object) -> None:
    assert safe_json_loads(text, default="D") == expected


def test_literal_eval_stage_rejects_non_json_types() -> None:
    assert not isinstance(safe_json_loads("(1, 2)", default="d"), tuple)
    assert safe_json_loads("b'hi'", default="d") == "d"


class TestSecurityFix:

    def test_nested_structures_no_crash(self):
        depth = 5000
        nested_list_str = (('[' * depth) + (']' * depth))
        try:
            result = safe_python_literal_eval(nested_list_str, default='fallback')
            assert isinstance(result, list) or (result == 'fallback')
        except Exception as e:
            pytest.fail(f'safe_python_literal_eval crashed with {type(e).__name__}: {e}')

    def test_large_input_no_crash(self):
        large_input = (('[' + ('1,' * 1000000)) + '1]')
        try:
            result = safe_python_literal_eval(large_input, default='fallback')
            assert isinstance(result, list) or (result == 'fallback')
        except Exception as e:
            pytest.fail(f'safe_python_literal_eval crashed with {type(e).__name__}: {e}')

    def test_common_literals(self):
        assert safe_python_literal_eval('True') is True
        assert safe_python_literal_eval('true') is True
        assert safe_python_literal_eval('False') is False
        assert safe_python_literal_eval('false') is False
        assert safe_python_literal_eval('None') is None
        assert safe_python_literal_eval('none') is None
        assert safe_python_literal_eval('null') is None
        assert safe_python_literal_eval('NULL') is None
        assert safe_python_literal_eval('123') == 123
        assert safe_python_literal_eval('"hello"') == 'hello'
        assert safe_python_literal_eval("'hello'") == 'hello'

    def test_json_structures(self):
        assert safe_python_literal_eval('[1, 2, 3]') == [1, 2, 3]
        assert safe_python_literal_eval('{"a": 1}') == {'a': 1}

    def test_single_quoted_strings_restricted(self):
        assert safe_python_literal_eval("'safe'") == 'safe'
        assert safe_python_literal_eval("'it\\'s unsafe'", default='fallback') == 'fallback'

    def test_non_json_python_literals_fallback(self):
        assert safe_python_literal_eval('(1, 2)', default='(1, 2)') == '(1, 2)'
        assert safe_python_literal_eval("{'a': 1}", default='fallback') == 'fallback'

    def test_smolagents_deserializer(self):
        assert safe_python_literal_eval('{"type": "string"}') == {'type': 'string'}
