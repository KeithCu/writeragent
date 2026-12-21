# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Normalize LibreOffice formula strings for Excel-oriented parsers."""

from __future__ import annotations


from plugin.calc.python.formula_edit import normalize_formula_string
from plugin.framework.deal_shim import DEAL_MAX_SOURCE, str_bounded, deal, inverse_ensure

# Quote-machine / typical formula alphabet. Pytest keeps Unicode (curly quotes);
# CrossHair uses this closed set.
_LO_FORMULA_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789=();,\"'<>:+-*/^&%$.!_[]{}# \t\n")


def _deal_lo_formula_ok_pytest(formula: object) -> bool:
    return str_bounded(formula, DEAL_MAX_SOURCE)


_deal_lo_formula_ok = _deal_lo_formula_ok_pytest


# Track both "..." and '...' literals plus {...} depth so ';' inside quoted sheet names
# or array constants is not rewritten to ','.
def _scan_quotes(s: str) -> str:
    out: list[str] = []
    i = 0
    quote = ""  # open text literal or quoted sheet name
    depth = 0  # inside {...}: ';' is the array column separator
    while i < len(s):
        ch = s[i]
        if quote:
            doubled = ch == quote and i + 1 < len(s) and s[i + 1] == quote
            if ch == quote and not doubled:
                quote = ""
            step = 2 if doubled else 1
        elif ch in ('"', "'"):
            quote = ch
            step = 1
        elif ch == "{":
            depth += 1
            step = 1
        elif ch == "}" and depth:
            depth -= 1
            step = 1
        elif ch == ";" and depth == 0:
            out.append(",")
            i += 1
            # An argument of only spaces (IPMT(r;p;n;pv; ;1)) is an empty argument, like ";;". The
            # parser would drop it and shift the next argument into its place.
            j = i
            while j < len(s) and s[j] == " ":
                j += 1
            if j < len(s) and s[j] in ";)":
                i = j
            continue
        else:
            step = 1
        out.append(s[i : i + step])
        i += step
    return "".join(out)


# Two nested ensures (curly-quote scan + unquoted semicolon scan) skip
# under CrossHair; cheap str post and the implementation loop stay.
@deal.pre(lambda formula: _deal_lo_formula_ok(formula))
@deal.post(lambda result: isinstance(result, str))
@inverse_ensure(lambda formula, result: "\u201c" not in result and "\u201d" not in result)
@inverse_ensure(lambda formula, result: _scan_quotes(result) == result)
def normalize_lo_formula_for_parse(formula: str) -> str:
    """Map LO ``;`` argument separators to ``,`` for parse-only backends.

    Only replaces ``;`` outside double-quoted strings, single-quoted sheet
    names, and ``{...}`` array constants (the tokenizer uses ``;`` as the
    array column separator).
    """
    raw = normalize_formula_string(formula)
    return _scan_quotes(raw)
