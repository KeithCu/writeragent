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

"""JSON repair and robust parsing utilities for WriterAgent."""

from __future__ import annotations

import ast
import json
import logging
import re
from typing import Any, NamedTuple

from plugin.framework.deal_shim import deal

log = logging.getLogger(__name__)

_JSON_PARSE_ERRORS = (ValueError, TypeError, RecursionError)


def replace_lone_surrogates(text: str) -> str:
    """Join UTF-16 surrogate pairs in *text* and replace unpaired halves with U+FFFD."""
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


_LATEX_CLASH_WORDS = [
    # \a (Bell)
    "alpha",
    "approx",
    "ast",
    "angle",
    "arccos",
    "arcsin",
    "arctan",
    "arg",
    "aleph",
    "amalg",
    # \b (Backspace)
    "beta",
    "begin",
    "bar",
    "bot",
    "bullet",
    "bmod",
    "boldsymbol",
    "bigcup",
    "bigcap",
    "bigg",
    "backslash",
    "bf",
    "bm",
    "big",
    "bigodot",
    "bigoplus",
    "bigotimes",
    "biguplus",
    "bigvee",
    "bigwedge",
    "box",
    "breve",
    "buildrel",
    "bumpeq",
    # \f (Formfeed)
    "frac",
    "forall",
    "varphi",
    "fbox",
    "framebox",
    "flat",
    "frown",
    # \n (Newline)
    "nabla",
    "neq",
    "nu",
    "norm",
    "notin",
    "newline",
    "nRightarrow",
    "nleftarrow",
    "nLeftrightarrow",
    "natural",
    "ne",
    "nearrow",
    "neg",
    "ni",
    "not",
    "nwarrow",
    # \r (Carriage Return)
    "right",
    "rho",
    "rangle",
    "rightarrow",
    "rbrace",
    "rbrack",
    "rceil",
    "rfloor",
    "renewcommand",
    "require",
    "Rightarrow",
    "Re",
    "rightleftharpoons",
    "rm",
    "rtimes",
    # \t (Tab)
    "times",
    "text",
    "tau",
    "theta",
    "tilde",
    "tan",
    "tfrac",
    "triangle",
    "to",
    "textbf",
    "textit",
    "texttt",
    "top",
    "triangleright",
    # \v (Vertical Tab)
    "vec",
    "varepsilon",
    "varpi",
    "varrho",
    "varsigma",
    "vartheta",
    "vdash",
    "vee",
    "vert",
    "Vert",
]

# JSON strings allow \" \\ \/ \b \f \n \r \t \uXXXX. A single backslash before
# a clash word is LaTeX the model forgot to escape (`\nabla`, `\times`,
# `\frac`, `\beta`). Dropping every word that starts with b/f/n/r/t leaves
# those commands as a valid escape plus leftover letters. json.loads then
# turns `\n` into a newline and returns, so step 2 never sees a control
# character (the source still has backslash + letter).
# A two-letter escape word followed by "." + a letter is not the command:
# `\ne.g.` / `\ni.e.` / `\nu.s.` are a newline plus an abbreviation.
# `_` and digits are word characters, so a `\b` word boundary misses
# `\alpha_1` and `\times2`. json.loads (or literal_eval for `\a`) then
# keeps the control character and drops the backslash.
# A letter lookahead still rejects `\alphax`.
# After the JSON-escape letter, a lone letter or a short ordinary word is
# also a line of prose or code (`\ni`, `\ne`, `\nu`, `\neq`, `\to`, `\tan`, `\top`).
# Those stay JSON escapes unless the same string looks like math or the clash
# sits inside a `$...$` pair.
_escape_map = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
_LATEX_CLASH_RE = re.compile(r"(?<!\\)\\(" + "|".join(_LATEX_CLASH_WORDS) + r")(?![A-Za-z])")
_ORDINARY_CLASH_RESTS = frozenset({"an", "eq", "op"})
# A lone space, `{`, or operator before `\n`/`\t` is math (`a \ne b`). `>`, `}`,
# and `*` end ordinary lines (`<br>`, a dict, italics). A doubled character
# (`  `, `--`, `==`) is a line ending or punctuation, not an operator.
_MATH_BEFORE_CLASH = frozenset(" {+-/=<^")
_JSON_ESCAPE_LETTERS = frozenset("ntrbf")
_JSON_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
# Only newline and tab clashes are ambiguous; `\bm` and `\rm` stay LaTeX.
_AMBIGUOUS_CLASH_WORDS = frozenset(
    word
    for word in _LATEX_CLASH_WORDS
    if word[0] in "nt" and ((len(word) == 2 and word[1].isalpha()) or word[1:] in _ORDINARY_CLASH_RESTS)
)


class _StringMathSpan(NamedTuple):
    start: int
    end: int
    shows_math: bool
    dollar_spans: tuple[tuple[int, int], ...]


class _PayloadMathFlags(NamedTuple):
    spans: tuple[_StringMathSpan, ...]
    whole_math: bool
    whole_dollars: tuple[tuple[int, int], ...]


def _skip_backslash(chunk: str, pos: int) -> int:
    r"""Advance past a backslash escape at *pos*, skipping escaped ``$`` signs.

    When a run of backslashes immediately precedes ``$``, only a multiple of
    four leaves ``$`` unescaped: ``\\$`` in JSON decodes to LaTeX ``\$``,
    whereas ``\\\\$`` decodes to ``\\`` followed by a delimiter ``$``.
    """
    # crosshair: off
    length = len(chunk)
    end = pos
    while end < length and chunk[end] == "\\":
        end += 1
    count = end - pos
    if end < length and chunk[end] == "$":
        return end if count % 4 == 0 else end + 1
    if end >= length:
        return length
    if count % 2 == 0:
        return end
    # Keep a trailing single backslash escape for the next iteration so inline
    # scanning still inspects `\n` clash words and `\n`/`\t`/`\r` whitespace.
    return pos + 2 if count == 1 else end - 1


def _dollar_math_spans(chunk: str, offset: int = 0) -> tuple[tuple[int, int], ...]:
    """Half-open content ranges of paired ``$...$`` and ``$$...$$`` in *chunk*."""
    # crosshair: off
    if "$" not in chunk:
        return ()
    spans: list[tuple[int, int]] = []
    i = 0
    length = len(chunk)
    while i < length:
        if chunk[i] == "\\":
            i = _skip_backslash(chunk, i)
            continue
        if chunk[i] != "$":
            i += 1
            continue
        if chunk.startswith("$$", i):
            body_start = i + 2
            j = body_start
            closed = -1
            while j < length:
                if chunk[j] == "\\":
                    j = _skip_backslash(chunk, j)
                    continue
                if chunk.startswith("$$", j):
                    if chunk[body_start:j].strip():
                        closed = j
                    break
                j += 1
            if closed >= 0:
                spans.append((offset + body_start, offset + closed))
                i = closed + 2
            else:
                i += 2
            continue
        body_start = i + 1
        # Inline `$...$` cannot open on a space, though decoded control chars
        # (`\n`, `\t`) can sit right after `$` in `$\nu$` or `$\to$`.
        if body_start >= length or chunk[body_start] == " ":
            i += 1
            continue
        j = body_start
        prev_was_space = False
        closed = -1
        while j < length:
            # Inline `$...$` does not cross a plain line break; stop unless `\n`
            # or a decoded newline begins an ASCII-letter LaTeX clash word
            # (`\ne`, `\ni`, `\nu`, `\nabla`), matching `_LATEX_CLASH_RE`'s boundary.
            if chunk[j] == "\n" or chunk.startswith("\\n", j):
                k = word_start = j + 1 + (chunk[j] == "\\")
                while k < length and chunk[k].isascii() and chunk[k].isalpha():
                    k += 1
                if "n" + chunk[word_start:k] not in _LATEX_CLASH_WORDS:
                    break
            if chunk[j] == "\\":
                next_j = _skip_backslash(chunk, j)
                # Raw `\n`, `\t`, and `\r` escapes count as whitespace before a closing `$`.
                prev_was_space = next_j == j + 2 and chunk[j + 1] in "ntr"
                j = next_j
                continue
            if chunk[j] == "$":
                # Reject `$$`, whitespace/escape before `$` (`from $5 to $10`), and a
                # following digit (`$5 and $10`) so currency signs do not close inline math.
                if (
                    not chunk.startswith("$$", j)
                    and not prev_was_space
                    and (j + 1 >= length or not chunk[j + 1].isdigit())
                ):
                    closed = j
                break
            prev_was_space = chunk[j].isspace()
            j += 1
        if closed >= 0:
            spans.append((offset + body_start, offset + closed))
            i = closed + 1
        else:
            i += 1
    return tuple(spans)


def _chunk_math_info(chunk: str, offset: int = 0) -> tuple[bool, tuple[tuple[int, int], ...]]:
    """Return ``(shows_math, dollar_spans)`` for *chunk* at *offset* in the payload.

    ``dollar_spans`` is left empty when *shows_math* is already True.
    """
    # crosshair: off
    if _json_string_shows_math(chunk):
        return True, ()
    return False, _dollar_math_spans(chunk, offset)


def _json_string_math_flags(text: str) -> _PayloadMathFlags:
    """Quoted string spans with math flags and ``$`` spans, plus whole-payload fallback.

    Scans both double- and single-quoted strings (for JSON and Python-repr
    payloads). Spans are half-open content ranges; an unclosed string runs to
    the end. When no quoted string contains a match, the whole payload is used.
    """
    # crosshair: off
    spans: list[_StringMathSpan] = []
    quote = ""
    prev = ""
    start = 0
    i = 0
    length = len(text)
    while i < length:
        char = text[i]
        if not quote:
            # An apostrophe after a letter is prose around the JSON (`Here's`), not a string.
            if char == '"' or (char == "'" and prev in "{[,:("):
                quote = char
                start = i + 1
            elif not char.isspace():
                prev = char
            i += 1
            continue
        if char == "\\":
            i += 2
            continue
        if char == quote:
            shows_math, dollar_spans = _chunk_math_info(text[start:i], start)
            spans.append(_StringMathSpan(start, i, shows_math, dollar_spans))
            quote = ""
            prev = char
        i += 1
    if quote:
        shows_math, dollar_spans = _chunk_math_info(text[start:], start)
        spans.append(_StringMathSpan(start, length, shows_math, dollar_spans))
    whole_math, whole_dollars = _chunk_math_info(text)
    return _PayloadMathFlags(tuple(spans), whole_math, whole_dollars)


def _json_string_shows_math(chunk: str) -> bool:
    """True when *chunk* has ``\\(``, ``\\[``, or an unambiguous LaTeX command."""
    # crosshair: off
    if "\\(" in chunk or "\\[" in chunk:
        return True
    i = 0
    length = len(chunk)
    while i < length:
        if chunk[i] != "\\":
            i += 1
            continue
        # A doubled backslash is an escaped backslash. A model that wrote `\\`
        # knows how to escape, so a later single `\n` is a line break.
        if i + 1 < length and chunk[i + 1] == "\\":
            i += 2
            continue
        j = i + 1
        if j >= length:
            i += 1
            continue
        # `\uXXXX` is a JSON unicode escape even when the first hex digit is a letter.
        if chunk[j] == "u" and j + 4 < length and all(c in _JSON_HEX_DIGITS for c in chunk[j + 1 : j + 5]):
            i = j + 5
            continue
        if not chunk[j].isalpha():
            i += 1
            continue
        k = j
        while k < length and chunk[k].isalpha():
            k += 1
        word = chunk[j:k]
        if word in _JSON_ESCAPE_LETTERS:
            i = k
            continue
        if word[0] in _JSON_ESCAPE_LETTERS:
            # `\nwhile` is a newline plus a word. Only a clash command such as
            # `\nabla` or `\times` counts as math; `\ni` stays ambiguous.
            if word in _LATEX_CLASH_WORDS and word not in _AMBIGUOUS_CLASH_WORDS:
                return True
            i = k
            continue
        return True
    return False


def _ambiguous_clash_is_math(text: str, index: int, math_flags: _PayloadMathFlags) -> bool:
    """True when a short clash at *index* is math, not a line break or tab."""
    # crosshair: off
    if index > 0 and text[index - 1] in _MATH_BEFORE_CLASH:
        if index < 2 or text[index - 2] != text[index - 1]:
            return True
    for span in math_flags.spans:
        if span.start <= index < span.end:
            return span.shows_math or any(s <= index < e for s, e in span.dollar_spans)
    return math_flags.whole_math or any(s <= index < e for s, e in math_flags.whole_dollars)


def _double_latex_clash(match: re.Match[str], math_flags: _PayloadMathFlags) -> str:
    """Double one backslash before a clash word, except dotted abbreviations."""
    # CrossHair cannot build a symbolic re.Match argument, so cover skips this helper.
    # crosshair: off
    word = match.group(1)
    tail = match.string[match.end() : match.end() + 2]
    if len(word) == 2 and word[:1] in _escape_map and tail[:1] == "." and tail[1:2].isalpha():
        return match.group(0)
    if word in _AMBIGUOUS_CLASH_WORDS and not _ambiguous_clash_is_math(match.string, match.start(), math_flags):
        return match.group(0)
    return "\\\\" + word


_SILENT_CORRUPTIONS = tuple(
    (word, _escape_map[word[0]] + word[1:], "\\\\" + word)
    for word in _LATEX_CLASH_WORDS
    if word[0] in _escape_map
)


def _repair_latex_clashes(text: str) -> str:
    """Escape backslashes for LaTeX commands that conflict with JSON escapes."""
    # crosshair: off
    # 1. Double a single backslash on a LaTeX clash word (`\nabla` -> `\\nabla`)
    # so json.loads keeps the command. `\ne.g.` stays a newline. A short clash
    # such as `\ni` stays a newline unless the string looks like math or the
    # clash sits inside a `$...$` pair.
    math_flags = _json_string_math_flags(text)
    text = _LATEX_CLASH_RE.sub(
        lambda match: _double_latex_clash(match, math_flags),
        text,
    )

    # 2. Handle cases where the LLM sent a single backslash in the network JSON,
    # which the outer json.loads already silently evaluated as a control character
    # (e.g. \nabla -> \n + abla). A newline plus a lone "i" is the same clash
    # as `\ni` and stays a newline unless the string looks like math or the
    # clash sits inside a `$...$` pair.
    math_flags = _json_string_math_flags(text)
    for word, corrupted, repaired in _SILENT_CORRUPTIONS:
        new_text = _replace_control_token(text, corrupted, repaired, word, math_flags)
        if new_text != text:
            math_flags = _json_string_math_flags(new_text)
        text = new_text

    return text


def _replace_control_token(
    text: str,
    corrupted: str,
    repaired: str,
    word: str,
    math_flags: _PayloadMathFlags,
) -> str:
    """Replace *corrupted* only when it is not the prefix of a longer word."""
    # crosshair: off
    # A real newline before "example" or "end" must stay a newline; replacing
    # every control-character prefix would turn that "e" into `\ne`.
    pieces: list[str] = []
    start = 0
    ambiguous = word in _AMBIGUOUS_CLASH_WORDS
    while True:
        found = text.find(corrupted, start)
        if found < 0:
            pieces.append(text[start:])
            return "".join(pieces)
        end = found + len(corrupted)
        nxt = text[end : end + 1]
        if nxt.isalnum() or nxt == "_":
            pieces.append(text[start:end])
            start = end
            continue
        # A two-letter command plus "." + a letter is an abbreviation
        # (newline + "e.g."), not LaTeX. A longer command (`\nabla.`) still
        # matches: its corrupted form is longer than the control char + one letter.
        if len(corrupted) == 2 and nxt == "." and text[end + 1 : end + 2].isalpha():
            pieces.append(text[start:end])
            start = end
            continue
        if ambiguous and not _ambiguous_clash_is_math(text, found, math_flags):
            pieces.append(text[start:end])
            start = end
            continue
        pieces.append(text[start:found])
        pieces.append(repaired)
        start = end


def repair_json(text: str) -> str:
    """Attempt to repair common JSON syntax errors from LLMs using json-repair.

    Handles:
    1. Truncated JSON (missing closing braces/brackets)
    2. Trailing commas
    3. Unquoted keys
    4. Single quotes vs double quotes
    5. Missing values

    Returns:
        The repaired JSON string.
    """
    # crosshair: off
    if not isinstance(text, str):
        return str(text)
    stripped = text.strip()
    if not stripped:
        return stripped
    try:
        import json_repair
    except ImportError:
        log.warning("json_repair is not installed; leaving JSON unrepaired")
        return stripped
    return str(json_repair.repair_json(stripped, return_objects=False))


@deal.ensure(lambda text, default=None, strict=False, result=None: isinstance(text, (str, bytes, bytearray)) or result is default)
@deal.ensure(lambda text, default=None, strict=False, result=None: not (isinstance(text, str) and text.strip() == "") or result is default)
def safe_json_loads(text: Any, default: Any = None, strict: bool = False) -> Any:
    """Safely parse a JSON string into a Python object with optional robust repair logic.

    Attempts (non-strict / LLM mode; keep this list in sync with the body):
    1. Standard json.loads
    2. json.loads with strict=False (handles raw control chars, per hermes-agent)
    3. ast.literal_eval (single quotes and Python-isms; tuples, sets, and bytes are rejected)
    4. repair_json + json.loads (truncated / malformed JSON)

    Do not swap 3 and 4 to "repair first" without golden tests: literal_eval
    accepting a truncated fragment is accepted behavior, not a bug.

    Args:
        text: The string to parse.
        default: The value to return if parsing fails. Defaults to None.
        strict: If True, only use standard JSON parsing (no repair). Defaults to False.

    Returns:
        The parsed Python object or the default value if an error occurs.
    """
    # crosshair: off
    if not isinstance(text, (str, bytes, bytearray)):
        return default

    # Ensure we are working with a string for repair logic
    raw_text = text.decode("utf-8", errors="replace") if isinstance(text, (bytes, bytearray)) else text
    if not raw_text.strip():
        return default

    # In strict mode, only RFC 8259 standard JSON parsing is allowed.
    # Pass raw_text to json.loads. strip() drops Unicode whitespace such as
    # \x1f, which is not valid JSON whitespace, so '0\x1f' would parse as 0
    # instead of returning default.
    if strict:
        try:
            return json.loads(raw_text)
        except _JSON_PARSE_ERRORS:
            return default

    stripped = raw_text.strip()

    # Pre-process string to fix unescaped LaTeX commands that coincide with valid JSON escapes
    # e.g., "\times" is natively treated as <tab>imes. We replace it with "\\times".
    stripped = _repair_latex_clashes(stripped)

    # 1. Standard attempt
    try:
        return json.loads(stripped)
    except _JSON_PARSE_ERRORS:
        pass

    # 2. strict=False attempt (handles bare control characters in non-strict LLM mode)
    try:
        parsed = json.loads(stripped, strict=False)
        # Stage name only. Logging the source would dump secrets and document text.
        log.debug("safe_json_loads stage=%s", "non-strict")
        return parsed
    except _JSON_PARSE_ERRORS:
        pass

    # 3. ast.literal_eval fallback (handles single quotes and Python-isms)
    # Inspired by hermes-agent/environments/tool_call_parsers/qwen3_coder_parser.py
    # Do not swap this ahead of repair: literal_eval accepting a truncated
    # fragment is accepted behavior, not a bug.
    try:
        # literal_eval accepts 'True', 'False', 'None' and single-quoted strings.
        parsed = ast.literal_eval(stripped)
        # literal_eval also returns tuples, sets, and bytes. Callers expect JSON.
        if parsed is None or type(parsed) in (bool, int, float, str, list, dict):
            log.debug("safe_json_loads stage=%s", "literal_eval")
            return parsed
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        pass

    # 4. Repair attempt for truncated or malformed JSON.
    try:
        repaired = repair_json(stripped)
        if repaired != stripped:
            parsed = json.loads(repaired, strict=False)
            log.debug("safe_json_loads stage=%s", "json_repair")
            return parsed
    except Exception:
        # json_repair can raise on input it cannot parse; any failure returns the default.
        log.debug("safe_json_loads repair failed", exc_info=True)

    return default


def safe_python_literal_eval(text: Any, default: Any = None) -> Any:
    """Safely parse a Python-style literal (e.g. from an LLM) without using ast.literal_eval.
    Supports scalars (bool, None, number, string) and simple JSON-compatible lists/dicts.
    Returns the default value if it doesn't look like a simple literal.

    Args:
        text: The string to parse.
        default: The value to return if parsing fails. Defaults to None.

    Returns:
        The parsed Python object or the default value if an error occurs.
    """
    # crosshair: off
    if not isinstance(text, (str, bytes, bytearray)):
        return default

    stripped = text.strip()
    if not stripped:
        return default

    # 1. Try standard JSON first (handles numbers, double-quoted strings, bools, null)
    # Use strict=True as literal_eval fallback is handled separately below for booleans/strings.
    data = safe_json_loads(stripped, default=None, strict=True)
    if data is not None:
        return data

    # 2. Handle Python-style booleans and None (which JSON calls true/false/null)
    # Case-insensitive checks to handle various LLM formatting quirks robustly
    if isinstance(stripped, str):
        mapping = {"true": True, "false": False, "none": None, "null": None}
        lower = stripped.lower()
        if lower in mapping:
            return mapping[lower]

    # 3. Handle simple single-quoted string unquoting: 'abc' -> abc
    # This avoids ast.literal_eval for basic string normalization.
    if isinstance(stripped, str) and len(stripped) >= 2 and stripped[0] == "'" and stripped[-1] == "'":
        inner = stripped[1:-1]
        # Only unquote if it's a simple string (no internal single quotes or backslashes)
        if "'" not in inner and "\\" not in inner:
            return inner

    return default
