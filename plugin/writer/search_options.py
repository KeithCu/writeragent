# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Search argument options shared by Writer, Calc, Draw and the research grep: the case flag and its ladder, result caps, regex validation and messages, and integer parameter checks."""

from __future__ import annotations

import re as re_mod
from typing import Any, cast

import uno

from plugin.framework.uno_context import get_ctx, get_service_manager


MAX_SEARCH_REPLACEMENTS = 200
DEFAULT_SEARCH_RESULTS = 20
SEARCH_CASE_SENSITIVE_DEFAULT = False


def case_sensitive_param() -> dict[str, Any]:
    """Schema property for search tools whose omitted case_sensitive means case-insensitive.

    The exact-first ladder tools use LADDER_CASE_SENSITIVE_DESCRIPTION and no default.
    """
    return {
        "type": "boolean",
        "default": SEARCH_CASE_SENSITIVE_DEFAULT,
        "description": "Case-sensitive match. The result includes matched_case_sensitive for the mode that ran.",
    }


def resolve_case_sensitive(raw: Any) -> bool:
    """Missing and JSON null both use SEARCH_CASE_SENSITIVE_DEFAULT."""
    if raw is None:
        return SEARCH_CASE_SENSITIVE_DEFAULT
    return bool(raw)


MAX_SEARCH_HITS = 10000


# Quote/dash folding and the matched_* result fields are explained once in
# APPLY_DOCUMENT_TARGET_RULES (plugin/framework/prompts.py).
LADDER_CASE_SENSITIVE_DESCRIPTION = (
    "Omit to match exact case first and ignore case only when nothing matches; "
    "true or false forces that mode."
)


def explicit_case_sensitive(raw: Any) -> bool | None:
    """Return None when omitted or JSON null (use the case ladder), else bool(raw)."""
    if raw is None:
        return None
    return bool(raw)


def case_ladder(case_sensitive: bool | None) -> tuple[bool, ...]:
    """Return case-sensitivity passes: (True, False) when omitted, else (case_sensitive,)."""
    return (True, False) if case_sensitive is None else (case_sensitive,)


def validate_regex_pattern(pattern: str) -> str | None:
    """Return an error message when *pattern* is not valid Python regex, else None.

    Used by paths that run Python re directly (Draw shape text, Writer floating shape
    and comment sweeps). Writer body search uses LibreOffice's ICU engine and validates
    via validate_icu_regex instead.
    """
    try:
        re_mod.compile(pattern)
    except re_mod.error as rex:
        return str(rex)
    return None


ICU_REGEX_REJECTED = (
    "LibreOffice's ICU regex engine rejects it. Patterns use ICU syntax, which differs "
    "from Python re: named groups are (?<name>...) not (?P<name>...), backreferences by "
    "name are \\k<name>, and \\p{Lu} style classes are allowed"
)


def validate_icu_regex(ctx: Any, pattern: str) -> str | None:
    """Return an error message when LibreOffice's ICU engine cannot compile *pattern*, else None.

    LibreOffice reports a bad regex as "no match" (i18npool TextSearch::RESrchPrepare resets the
    matcher; RESrchFrwrd then returns no result), so a document search cannot tell a typo from
    zero hits. Compile ".|(?:pattern)" with the TextSearch2 service and search the one-character
    text "a": the "." branch always matches, so a hit means the whole pattern, including the
    user's part, compiled. Patterns with unclosed \\Q literal quotes or unbalanced parentheses
    matching the wrapper may produce false negatives or false positives. Main thread only.
    """
    smgr = get_service_manager(ctx)
    if smgr is None:
        ctx = get_ctx()
        smgr = get_service_manager(ctx)
    if smgr is None:
        return None
    ts = smgr.createInstanceWithContext("com.sun.star.util.TextSearch2", ctx)
    opts = cast("Any", uno.createUnoStruct("com.sun.star.util.SearchOptions2"))
    opts.AlgorithmType2 = uno.getConstantByName("com.sun.star.util.SearchAlgorithms2.REGEXP")
    opts.searchString = ".|(?:%s)" % pattern
    opts.Locale = uno.createUnoStruct("com.sun.star.lang.Locale")
    ts.setOptions2(opts)
    res = ts.searchForward("a", 0, 1)
    return None if int(res.subRegExpressions) > 0 else ICU_REGEX_REJECTED


def invalid_regex_tool_message(rex_msg: str) -> str:
    """Standard INVALID_REGEX message for tools."""
    return (
        "0 matches, and the pattern does not parse as a regular expression "
        "(%s). Fix the pattern, or set regex=false for a literal search." % rex_msg
    )


def search_results_cap_hint(returned: int, total_count: int) -> str:
    """Hint when a capped search omits matches (no offset pagination)."""
    return "Showing %d of %d. Narrow the query. This tool has no offset." % (returned, total_count)


def parse_non_negative_int(
    raw: Any, *, name: str = "occurrence"
) -> tuple[int | None, str | None]:
    """Validate a non-negative integer parameter."""
    if raw is None:
        return None, None
    if type(raw) is not int or raw < 0:
        return None, f"{name} must be a non-negative integer."
    return raw, None
