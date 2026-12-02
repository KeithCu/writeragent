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
"""Writer search: search tool and shared text-find helpers for edit/dry_run paths."""

from __future__ import annotations

import difflib
import logging
import re as re_mod
import unicodedata
from collections import deque
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Literal, cast

import uno
from plugin.doc.text_helpers import (
    FAILED,
    DeletionState,
    TrackedDeletions,
    get_document_length,
    get_string_without_tracked_deletions,
    is_text_table,
    iter_annotations,
    iter_elements,
    iter_xtext_paragraphs,
    normalize_linebreaks,
    read_visible_body,
    visible_point_in_paragraph,
    with_view_cursor_left_body_locked,
)
from plugin.draw.tree import is_group, iter_shape_addresses, shape_is_as_character
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
from plugin.framework.errors import ToolExecutionError, make_tool_error, reraise_if_disposed, uno_read
from plugin.framework.tool import ToolBase, ToolBaseDummy
from plugin.framework.uno_context import get_ctx, get_service_manager, supports_service, uno_same
from plugin.framework.worker_pool import run_in_background
from plugin.writer import html_import, html_import_styles, review_authors, xhtml_style_postprocess as xhtml_post
from plugin.writer.record_changes import redline_authors_per_range
from plugin.writer.review_scan import document_has_tracked_deletions

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


log = logging.getLogger("writeragent.writer")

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
_SHAPE_REGEX_TIMEOUT_SEC = 0.25
_shape_regex_inflight: Any = None

# Non-breaking / exotic spaces -> ASCII space. Length-preserving (each maps to a
# single BMP char) so character offsets into the document text stay valid. NBSP
# (U+00A0) in particular is a common artifact of prior edits and breaks literal
# search when old_content uses a normal space.
_SPACE_CODEPOINTS = (
    0x00A0,  # NO-BREAK SPACE
    0x202F,  # NARROW NO-BREAK SPACE
    0x2007,  # FIGURE SPACE
    0x2009,  # THIN SPACE
    0x2000,  # EN QUAD
    0x2001,  # EM QUAD
    0x2002,  # EN SPACE
    0x2003,  # EM SPACE
    0x2004,  # THREE-PER-EM SPACE
    0x2005,  # FOUR-PER-EM SPACE
    0x2006,  # SIX-PER-EM SPACE
    0x2008,  # PUNCTUATION SPACE
    0x200A,  # HAIR SPACE
    0x205F,  # MEDIUM MATHEMATICAL SPACE
    0x3000,  # IDEOGRAPHIC SPACE
)
SPACE_NORMALIZE_MAP = {cp: " " for cp in _SPACE_CODEPOINTS}


def _char_class(cps: tuple[int, ...]) -> str:
    return "[" + "".join(f"\\u{cp:04x}" for cp in cps) + "]"


HORIZONTAL_SPACE_CLASS = _char_class((0x20, 0x09, *_SPACE_CODEPOINTS))
_HORIZONTAL_SPACE_CHARS = frozenset(chr(cp) for cp in (0x20, 0x09, *_SPACE_CODEPOINTS))
_SOFT_HYPHEN = "\u00ad"


def is_horizontal_space(s: str) -> bool:
    """True when *s* is non-empty and consists solely of horizontal whitespace."""
    return bool(s) and all(ch in _HORIZONTAL_SPACE_CHARS for ch in s)


# Quotes and dashes folding for lenient search. Straight or curly quotes and
# hyphen/dash variants match across styles so subtle punctuation differences
# between user prompts and document text do not break find-and-replace.
_SINGLE_QUOTE_CODEPOINTS = (0x0027, 0x2018, 0x2019, 0x201A, 0x201B)
_DOUBLE_QUOTE_CODEPOINTS = (0x0022, 0x201C, 0x201D, 0x201E, 0x201F)
_DASH_CODEPOINTS = (0x002D, 0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212)

SINGLE_QUOTE_CLASS = _char_class(_SINGLE_QUOTE_CODEPOINTS)
DOUBLE_QUOTE_CLASS = _char_class(_DOUBLE_QUOTE_CODEPOINTS)
DASH_CLASS = _char_class(_DASH_CODEPOINTS)

_SINGLE_QUOTE_RE = re_mod.compile(SINGLE_QUOTE_CLASS)
_DOUBLE_QUOTE_RE = re_mod.compile(DOUBLE_QUOTE_CLASS)
_DASH_RE = re_mod.compile(DASH_CLASS)
_FOLDABLE_RE = re_mod.compile(
    _char_class(_SINGLE_QUOTE_CODEPOINTS + _DOUBLE_QUOTE_CODEPOINTS + _DASH_CODEPOINTS)
)

_QUOTE_FOLD_MAP = {
    **{cp: "'" for cp in _SINGLE_QUOTE_CODEPOINTS if cp != 0x0027},
    **{cp: '"' for cp in _DOUBLE_QUOTE_CODEPOINTS if cp != 0x0022},
}
_PUNCT_FOLD_MAP = {
    **_QUOTE_FOLD_MAP,
    **{cp: "-" for cp in _DASH_CODEPOINTS if cp != 0x002D},
}

_FOLD_NORMALIZE_MAP = {
    **SPACE_NORMALIZE_MAP,
    **_PUNCT_FOLD_MAP,
}


@dataclass(frozen=True)
class MatchMode:
    """One literal-search pass for an edit or anchor tool.

    case_sensitive means letters must match the needle's case.
    folded means straight/curly quotes and hyphen/dash variants match each other.
    decoded_entities means the needle matched only after HTML character references were
    decoded, so callers diff against the decoded old_content.
    Spaces always fold because normalize_search_string_for_find already collapsed
    the needle's whitespace.
    """

    case_sensitive: bool
    folded: bool
    decoded_entities: bool = False

    def result_fields(self) -> dict[str, bool]:
        return {
            "matched_case_sensitive": self.case_sensitive,
            "matched_folded": self.folded,
        }


# Quote/dash folding and the matched_* result fields are explained once in
# APPLY_DOCUMENT_TARGET_RULES (plugin/framework/prompts.py).
LADDER_CASE_SENSITIVE_DESCRIPTION = (
    "Omit to match exact case first and ignore case only when nothing matches; "
    "true or false forces that mode."
)


class OccurrenceOutOfRange(IndexError):
    """Raised by find_occurrence_range when matches exist in *mode* but occurrence is past the end."""

    mode: MatchMode

    def __init__(self, message: str, mode: MatchMode) -> None:
        super().__init__(message)
        self.mode = mode


def explicit_case_sensitive(raw: Any) -> bool | None:
    """Return None when omitted or JSON null (use the case ladder), else bool(raw)."""
    if raw is None:
        return None
    return bool(raw)


def case_ladder(case_sensitive: bool | None) -> tuple[bool, ...]:
    """Return case-sensitivity passes: (True, False) when omitted, else (case_sensitive,)."""
    return (True, False) if case_sensitive is None else (case_sensitive,)


def match_modes(search_string: str, case_sensitive: bool | None) -> list[MatchMode]:
    """Ordered literal-search passes for *search_string*.

    Each case level tries exact quotes/dashes first, then folded quotes/dashes
    when the needle has both a foldable character and at least one letter or digit.
    """
    folds: tuple[bool, ...] = (
        (False, True)
        if _FOLDABLE_RE.search(search_string) and any(ch.isalnum() for ch in search_string)
        else (False,)
    )
    return [MatchMode(cs, f) for cs in case_ladder(case_sensitive) for f in folds]


# Literal shape and comment search folds typographic quotes; dashes and spaces
# stay literal here.
_SHAPE_QUOTE_FOLD = str.maketrans(_QUOTE_FOLD_MAP)

MIN_OVERSIZED_CHARS = 100
OVERSIZED_OLD_CONTENT_MESSAGE = (
    "old_content covers most of the document. Use target='full_document' with "
    "content only — do not pass the whole document as old_content."
)


def find_next_after_match(doc: Any, found: Any, sd: Any) -> Any:
    """Resume LO search after *found* — use getEnd() so the next hit starts after the match.

    A zero-length hit does not advance getEnd(), so returning None is what stops
    the edit-path loops at one empty range.
    """
    # A getString failure means the range is dead; it is not caught here because
    # findNext would raise the same error.
    if found.getString() == "":
        return None
    return doc.findNext(found.getEnd(), sd)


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


def shape_sweep_skip_reason(pattern: str, use_regex: bool) -> str | None:
    """The warning to report when the shape and comment sweeps cannot run *pattern*, else None.

    The body search hands a regex to LibreOffice's ICU engine, but the floating-shape and
    comment sweeps run Python re. A pattern that compiles in ICU but not in Python (for
    example \\p{Lu}) is skipped there, and the caller reports this sentence instead of
    silently returning no shape or comment hits.
    """
    if use_regex and validate_regex_pattern(pattern) is not None:
        return "shape/comment text not searched: pattern uses ICU-only syntax"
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
    matching the wrapper may produce false negatives or false positives. Main thread only, like
    every other UNO call in this module.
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


_ANNOTATION_SPAN_OPEN_RE = re_mod.compile(
    r"""<span\b[^>]*\btitle=(?:"annotation"|'annotation')[^>]*>""",
    re_mod.IGNORECASE,
)
_SPAN_TAG_RE = re_mod.compile(r"<(/?)span\b[^>]*>", re_mod.IGNORECASE)


def _strip_export_annotations(html: str) -> str:
    """Remove XHTML-exported annotation spans (which nest inner ``<span>`` elements).

    ``filter/source/xslt/odf2xhtml/export/common/body.xsl`` wraps each comment in
    ``<span title="annotation">`` with nested ``<span>`` children for author, date, and note.
    """
    if "annotation" not in html.lower():
        return html
    out: list[str] = []
    pos = 0
    while True:
        match = _ANNOTATION_SPAN_OPEN_RE.search(html, pos)
        if match is None:
            out.append(html[pos:])
            return "".join(out)
        out.append(html[pos : match.start()])
        depth = 1
        scan = match.end()
        while depth > 0:
            tag = _SPAN_TAG_RE.search(html, scan)
            if tag is None:
                return "".join(out)
            if tag.group(1):
                depth -= 1
            elif not tag.group(0).endswith("/>"):
                depth += 1
            scan = tag.end()
        pos = scan


def _fold_cluster(cluster: str, *, case_sensitive: bool, folded: bool) -> str:
    """Canonicalize one non-space text cluster using the shared search-folding rules.

    Final sigma is the only context-dependent mapping in ``str.lower``, so folding
    ``ς`` to ``σ`` keeps per-cluster folding equal to whole-string lowering.
    """
    norm = unicodedata.normalize("NFC", cluster).replace(_SOFT_HYPHEN, "")
    norm = norm.translate(_FOLD_NORMALIZE_MAP if folded else SPACE_NORMALIZE_MAP)
    return norm if case_sensitive else norm.lower().replace("ς", "σ")


def _fold_with_spans(
    s: str, *, case_sensitive: bool, folded: bool
) -> tuple[str, list[tuple[int, int]]]:
    """Fold *s* with the shared search-folding rules and map each char to ``(start, end)`` in *s*.

    Collapses runs of horizontal whitespace (including tabs and exotic spaces) to one ASCII space,
    drops soft hyphens, NFC-normalizes combining clusters, and optionally folds quotes/dashes/case.
    """
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch == _SOFT_HYPHEN:
            i += 1
            continue
        if ch in _HORIZONTAL_SPACE_CHARS:
            j = i + 1
            while j < n and (s[j] in _HORIZONTAL_SPACE_CHARS or s[j] == _SOFT_HYPHEN):
                j += 1
            chars.append(" ")
            spans.append((i, j))
            i = j
            continue
        j = i + 1
        while j < n and unicodedata.category(s[j]).startswith("M"):
            j += 1
        cluster = _fold_cluster(s[i:j], case_sensitive=case_sensitive, folded=folded)
        for out_ch in cluster:
            chars.append(out_ch)
            spans.append((i, j))
        i = j
    return "".join(chars), spans


def normalize_search_string_for_find(s: str) -> str:
    """Normalize linebreaks, NFC, soft hyphens, and horizontal space runs while keeping edge spaces."""
    # Literal search runs with SearchRegularExpression=True, where LibreOffice always strips
    # U+00AD from searched text unless the regex explicitly escapes it
    # (sw/source/core/crsr/findtxt.cxx:758-769).
    norm = normalize_linebreaks(s).replace(_SOFT_HYPHEN, "")
    if not norm.strip():
        return ""
    norm = unicodedata.normalize("NFC", norm.strip("\n"))
    return re_mod.sub(HORIZONTAL_SPACE_CLASS + "+", " ", norm)


def prepare_old_content(raw: Any) -> str:
    """Normalize old_content needle: strip markup, collapse horizontal space runs, keep edge spaces."""
    if raw is None:
        return ""
    text = str(raw)
    if not text.strip():
        return ""
    if html_import.content_has_markup(text):
        plain = html_import.plain_text_if_markup(_strip_export_annotations(text))
    else:
        plain = text
    plain = xhtml_post.decode_backslash_entities(plain)
    return normalize_search_string_for_find(plain)


def plain_old_content_for_diff(raw: Any) -> str:
    """Plain text of *raw* ``old_content`` preserving raw spacing/punctuation for lenient diffing."""
    if raw is None:
        return ""
    text = str(raw)
    if not text.strip():
        return ""
    if html_import.content_has_markup(text):
        return normalize_linebreaks(html_import.plain_text_if_markup(_strip_export_annotations(text)))
    return normalize_linebreaks(text).strip("\n")


def _is_diff_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == _SOFT_HYPHEN or unicodedata.category(ch).startswith("M")


def _is_hspace_token(tok: str) -> bool:
    return bool(tok) and tok[0] in _HORIZONTAL_SPACE_CHARS


def _tokenize_for_projection(text: str) -> list[str]:
    """Split *text* into lossless tokens: word runs, horizontal-space runs, linebreaks, or single chars."""
    tokens: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\r":
            if i + 1 < n and text[i + 1] == "\n":
                tokens.append("\r\n")
                i += 2
            else:
                tokens.append("\r")
                i += 1
        elif ch == "\n":
            tokens.append("\n")
            i += 1
        elif ch in _HORIZONTAL_SPACE_CHARS:
            j = i + 1
            while j < n and text[j] in _HORIZONTAL_SPACE_CHARS:
                j += 1
            tokens.append(text[i:j])
            i = j
        elif _is_diff_word_char(ch):
            j = i + 1
            while j < n and _is_diff_word_char(text[j]):
                j += 1
            tokens.append(text[i:j])
            i = j
        else:
            tokens.append(ch)
            i += 1
    return tokens


def _canonical_token(tok: str) -> str:
    """Fold *tok* under the shared search-folding rules."""
    if tok in ("\n", "\r", "\r\n") or _is_hspace_token(tok):
        return " "
    return _fold_cluster(tok, case_sensitive=False, folded=True)


def _tokens_align(doc_tokens: list[str], old_tokens: list[str]) -> bool:
    return len(doc_tokens) == len(old_tokens) and all(
        _canonical_token(dt) == _canonical_token(ot) for dt, ot in zip(doc_tokens, old_tokens)
    )


def project_lenient_replacement(doc_text: str, old_text: str, new_text: str) -> str:
    """Apply the model's ``old_text -> new_text`` diff onto *doc_text*, keeping edge spaces as context.

    - Edge spaces on *old_text* are match context: a deletion takes one separating space
      (so ``" paragrafo "`` → ``""`` or ``" "`` keeps one space instead of gluing words,
      while ``" paragrafo"`` → ``""`` takes that one space and ``"_"`` → ``" "`` stays a
      space), and a stray edge space on the needle alone is kept on a non-empty replacement
      (``"Primeiro "`` → ``"Um"`` keeps the trailing space; ``" is "`` → ``"was"`` keeps both).
    - When literal search matched *doc_text* leniently (folded quotes/dashes, case, tabs,
      NBSP/exotic spaces, space runs, soft hyphens, or NFC/NFD), tokens unchanged between
      *old_text* and *new_text* keep *doc_text*'s original characters instead of rewriting
      every folded difference across the match.
    """
    if not old_text:
        return new_text
    doc_tokens = _tokenize_for_projection(doc_text)
    old_tokens = _tokenize_for_projection(old_text)
    if not _tokens_align(doc_tokens, old_tokens):
        return new_text

    old_lead = _is_hspace_token(old_tokens[0])
    old_trail = _is_hspace_token(old_tokens[-1])
    if not new_text or is_horizontal_space(new_text):
        # A deletion takes one separating space: keep the document's leading space when both
        # edges were spaces, take that single space when only one edge was a space, and keep
        # literal space replacements when old_text had no edge spaces ("_" -> " ").
        if old_lead and old_trail:
            return doc_tokens[0]
        if old_lead or old_trail:
            return ""
        return new_text

    new_tokens = _tokenize_for_projection(new_text)
    # A stray edge space on old_text alone is match context, not text to delete on replace.
    if old_lead and not _is_hspace_token(new_tokens[0]):
        new_tokens = [old_tokens[0], *new_tokens]
    if old_trail and not _is_hspace_token(new_tokens[-1]):
        new_tokens = [*new_tokens, old_tokens[-1]]

    if doc_text == old_text:
        return "".join(new_tokens)
    if old_tokens == new_tokens:
        return doc_text

    # Strip matching token prefix/suffix before SequenceMatcher so long passages stay fast.
    n_min = min(len(old_tokens), len(new_tokens))
    prefix = 0
    while prefix < n_min and old_tokens[prefix] == new_tokens[prefix]:
        prefix += 1
    suffix = 0
    while suffix < n_min - prefix and old_tokens[-1 - suffix] == new_tokens[-1 - suffix]:
        suffix += 1

    mid_old = old_tokens[prefix : len(old_tokens) - suffix]
    mid_new = new_tokens[prefix : len(new_tokens) - suffix]
    # SequenceMatcher is quadratic on unmatched middle tokens; past 8000 tokens write the
    # model's text whole (with edge context applied) rather than stalling the UI thread.
    if len(mid_old) + len(mid_new) > 8000:
        return "".join(new_tokens)

    out: list[str] = list(doc_tokens[:prefix])
    sm = difflib.SequenceMatcher(a=mid_old, b=mid_new, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.extend(doc_tokens[prefix + i1 : prefix + i2])
        elif tag in ("replace", "insert"):
            out.extend(mid_new[j1:j2])
    if suffix:
        out.extend(doc_tokens[len(doc_tokens) - suffix :])
    return "".join(out)


# LibreOffice search runs on raw node text without a layout, so matches wholly inside pending
# deletions are filtered out and matches across a deleted paragraph break or regex across a deletion are not found.
_TRACKED_DELETION_HINT = (
    " This document has pending tracked deletions: matches inside deleted text are left out,"
    " and a phrase that runs across a deleted paragraph break is not found, nor is a regex that"
    " runs across a deletion. Use a shorter piece on one side of it."
)


def parse_non_negative_int(
    raw: Any, *, name: str = "occurrence"
) -> tuple[int | None, str | None]:
    """Validate a non-negative integer parameter."""
    if raw is None:
        return None, None
    if type(raw) is not int or raw < 0:
        return None, f"{name} must be a non-negative integer."
    return raw, None


def shape_only_search_response(subject: str, shape_name: str, *, review: bool = False) -> dict[str, Any]:
    """SHAPE_TEXT_NEEDS_DELEGATION payload: status, code, message, replaced_count 0."""
    note = "In review mode it cannot be edited as a tracked change; " if review else ""
    verb = "edit" if review else "Edit"
    message = (
        f"{subject} is only inside a drawing shape / floating text box ('{shape_name}'). "
        f"{note}{verb} it via the shapes toolset (delegate_to_subagent domain='shapes')."
    )
    return {
        "status": "error",
        "code": "SHAPE_TEXT_NEEDS_DELEGATION",
        "message": message,
        "replaced_count": 0,
    }


def build_search_not_found_response(
    doc: Any,
    needle: str,
    *,
    case_sensitive: bool | None = None,
    use_regex: bool = False,
    all_matches: bool = False,
    lenient: bool = True,
    subject: str = "old_content",
    refuse_oversized: bool = False,
    review: bool = False,
) -> dict[str, Any]:
    """Standardized search not-found response dictionary.

    The builder sweeps floating shapes so any search tool whose needle is confined
    to a shape directs the caller to the shapes toolset. The subject parameter names
    the tool parameter visible to the model (such as 'old_content' or 'search_text').
    The document model doc and a non-empty search needle are required.
    When refuse_oversized is True (used by old_content replace tools), a needle covering
    more than 50% of the document body without a close mismatch returns OLD_CONTENT_TOO_LARGE.
    """
    shape_name = drawing_shape_containing(
        doc,
        needle,
        use_regex=use_regex,
        case_sensitive=resolve_case_sensitive(case_sensitive),
    )
    if shape_name:
        return shape_only_search_response(subject, shape_name, review=review)

    # Near-miss mismatch detection: read the visible haystack once and share it between
    # closest_mismatch and the visible-text presence check below. Compute closest first so a
    # typo in a needle covering >50% of the body still gets a near-miss hint.
    hay = get_search_miss_haystack(doc) if not use_regex else ""
    closest = search_closest_mismatch(doc, needle, lenient=lenient, hay=hay) if not use_regex else None

    # The oversized refusal tells the model to use target='full_document', which
    # only the old_content edit tools have; callers opt in via refuse_oversized=True.
    if refuse_oversized and closest is None and not use_regex and old_content_covers_most(doc, len(needle)):
        return {
            "status": "error",
            "code": "OLD_CONTENT_TOO_LARGE",
            "message": OVERSIZED_OLD_CONTENT_MESSAGE,
            "replaced_count": 0,
            "oversized": True,
        }

    has_tracked = document_has_tracked_deletions(doc)
    hint = _TRACKED_DELETION_HINT if has_tracked else ""
    if all_matches:
        base_msg = "Replaced 0 occurrence(s). No matches found. Try a shorter substring." + hint
    else:
        base_msg = f"{subject} not found in document. Try a shorter, unique substring." + hint

    if closest:
        base_msg = f"{base_msg} {closest['message']}"
    elif not use_regex and _visible_text_contains_needle(hay, needle, lenient=lenient):
        if document_has_indexes(doc):
            base_msg = (
                f"{base_msg} The text is present in the document, but may sit inside a table of "
                "contents / index (not editable by search) or span a field, embedded object, or "
                "manual line break; edit a shorter piece outside the index or on one side of the break."
            )
        else:
            base_msg = (
                f"{base_msg} The text is present in the document, but LibreOffice search cannot match "
                "across a field, embedded object, or manual line break inside it; try a shorter piece "
                "on one side of the field, object, or break."
            )

    resp: dict[str, Any] = {
        "status": "error",
        "code": "OLD_CONTENT_NOT_FOUND",
        "message": base_msg,
        "replaced_count": 0,
    }
    if closest:
        resp["closest_match"] = closest["closest_match"]
        resp["diff_at"] = closest["diff_at"]
    return resp


AnchorMissKind = Literal["start", "end", "different_text", "overlap"]


def anchor_miss_message(kind: AnchorMissKind, *, tracked_deletions: bool = False) -> str:
    """Return an error message for a failed start_anchor or end_anchor search."""
    if kind == "start":
        msg = "start_anchor not found in document."
    elif kind == "different_text":
        msg = "end_anchor after start_anchor is not in the same text, so it cannot be one range."
    elif kind == "overlap":
        msg = (
            "end_anchor falls inside start_anchor instead of ending at or after it; "
            "choose an end_anchor that ends at or after start_anchor, or use old_content for a single phrase."
        )
    else:
        msg = "end_anchor not found after start_anchor."
    hint = _TRACKED_DELETION_HINT if tracked_deletions else ""
    return msg + hint


CROSSES_DELETION_MESSAGE = (
    "The matched text overlaps a pending tracked deletion, so it was not changed. Do not accept or "
    "reject that deletion; use a shorter piece of text on one side of it."
)
SELECTION_CROSSES_DELETION_MESSAGE = (
    "The selected text overlaps a pending tracked deletion, so it was not changed. Do not accept or "
    "reject that deletion; to change the selection, use target='search' on the text on one side of it."
)
_RECORDED_CROSSES_DELETION_ADVICE = (
    " With Track Changes on, this edit is recorded beside the deletion, so ask the user to turn "
    "Track Changes on if the whole passage must change."
)
UNRECORDED_CROSSES_DELETION_MESSAGE = CROSSES_DELETION_MESSAGE + _RECORDED_CROSSES_DELETION_ADVICE
_SELECTION_UNRECORDED_CROSSES_DELETION_MESSAGE = (
    SELECTION_CROSSES_DELETION_MESSAGE + _RECORDED_CROSSES_DELETION_ADVICE
)


def append_skipped_crossing_note(res: dict[str, Any], count: int) -> None:
    """Append the skipped-crossing-match count to an ``all_matches`` success result."""
    if count:
        res["message"] = (
            res["message"].rstrip()
            + f" {count} more match(es) run across a pending tracked deletion and were not changed."
        )


_UNRECORDED_IN_INSERTION_BODY = (
    " is part of another author's pending tracked insertion and Track Changes is off, "
    "so replacing it would change that insertion without a trace (rejecting it would no longer remove "
    "the new text); nothing was changed. Do not accept or reject that insertion; "
)
UNRECORDED_IN_INSERTION_MESSAGE = (
    "The matched text"
    + _UNRECORDED_IN_INSERTION_BODY
    + "use text outside it, or ask the user to turn Track Changes on so the edit is recorded beside it."
)
_SELECTION_UNRECORDED_IN_INSERTION_MESSAGE = (
    "The selected text"
    + _UNRECORDED_IN_INSERTION_BODY
    + "to change the selection, use target='search' on text outside it, "
    "or ask the user to turn Track Changes on so the edit is recorded beside it."
)
# Both dicts are keyed by the same codes from unrecorded_replace_refusals.
UNRECORDED_REFUSAL_MESSAGES: dict[str, str] = {
    "MATCH_CROSSES_DELETION": UNRECORDED_CROSSES_DELETION_MESSAGE,
    "MATCH_IN_PENDING_INSERTION": UNRECORDED_IN_INSERTION_MESSAGE,
}
_SELECTION_UNRECORDED_REFUSAL_MESSAGES: dict[str, str] = {
    "MATCH_CROSSES_DELETION": _SELECTION_UNRECORDED_CROSSES_DELETION_MESSAGE,
    "MATCH_IN_PENDING_INSERTION": _SELECTION_UNRECORDED_IN_INSERTION_MESSAGE,
}
FOREIGN_FORMAT_CHANGE_MESSAGE = (
    "The text to be replaced carries another author's pending tracked formatting change, so nothing "
    "was changed: replacing it while Track Changes records would remove that tracked change, and its "
    "formatting could no longer be rejected. Do not accept or reject that change; edit text outside "
    "it, or ask the user to review it first."
)
OWN_FORMAT_CHANGE_WARNING = (
    "The replaced text carried the agent's own pending tracked formatting change, which LibreOffice "
    "drops when that text is replaced, so rejecting the changes keeps that formatting. Tell the user."
)


def unrecorded_replace_refusals(doc: Any, deletions: TrackedDeletions, ranges: list[Any]) -> list[str | None]:
    """Per range, the error code that refuses replacing it with Track Changes off, or None.

    Deletion overlap is checked first. Otherwise a range overlapping a pending Insert not authored
    by WriterAgent is refused: with Track Changes off, ``DocumentContentOperationsManager::InsertString``
    (``sw/source/core/doc/DocumentContentOperationsManager.cxx``, ``SplitRedline(aPam)``) splits new
    text out of an existing redline and the replace deletes the inserted text outright, so Reject All
    would keep the new text. WriterAgent's own pending insertions stay editable.
    """
    if not ranges:
        return []
    codes: list[str | None] = [
        "MATCH_CROSSES_DELETION" if deletions.overlaps(r) else None for r in ranges
    ]
    remaining = [idx for idx, code in enumerate(codes) if code is None]
    if remaining:
        per_range = redline_authors_per_range(doc, [ranges[idx] for idx in remaining], "Insert")
        for idx, authors in zip(remaining, per_range):
            if authors - {review_authors.INSERT_AUTHOR}:
                codes[idx] = "MATCH_IN_PENDING_INSERTION"
    return codes


def format_change_check(
    doc: Any, ranges: list[Any], recorded: bool, *, skip_crossing: bool = False
) -> tuple[list[Any], dict[str, Any] | None, bool]:
    """``(ranges to edit, MATCH_CROSSES_FORMAT_CHANGE error or None, own)`` for a replace of *ranges*.

    Called for a search match, anchor range, non-collapsed selection, table cell, TOC refresh,
    targeted insert replace, and the whole body for ``full_document``. A tracked deletion that covers
    or overlaps a pending Format redline deletes or trims it
    (``DocumentRedlineManager::PreAppendDeleteRedline``, ``case RedlineType::Format``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), and the recorded replace inserts its new text
    inside the match first, which splits that redline at the match. Reject All then keeps the
    formatting. A range that overlaps another author's Format redline is left out when
    *skip_crossing* (all_matches) and refuses the edit otherwise; *own* is True when a kept range
    overlaps only the agent's own Format redlines. Unrecorded edits are not checked.
    """
    if not recorded or not ranges:
        return ranges, None, False
    per_range = redline_authors_per_range(doc, ranges, "Format")
    authors = set().union(*per_range)
    if not authors - review_authors.AGENT_AUTHORS:
        return ranges, None, bool(authors)
    kept: list[tuple[Any, set[str]]] = []
    if skip_crossing:
        kept = [(r, found) for r, found in zip(ranges, per_range) if not found - review_authors.AGENT_AUTHORS]
    if not kept:
        refusal = make_tool_error(
            FOREIGN_FORMAT_CHANGE_MESSAGE, code="MATCH_CROSSES_FORMAT_CHANGE", top_level={"replaced_count": 0}
        )
        return [], refusal, False
    return [r for r, _found in kept], None, any(found for _r, found in kept)


def replace_refusal(
    doc: Any, found: Any, *, recorded: bool, selection: bool = False
) -> tuple[dict[str, Any] | None, bool]:
    """``(refusal or None, own_format)`` for replacing one range.

    Unrecorded edits run ``unrecorded_replace_refusals``; recorded edits run
    ``format_change_check``. The two never both apply.
    """
    if recorded:
        _kept, refusal, own = format_change_check(doc, [found], True)
        return refusal, own
    code = unrecorded_replace_refusals(doc, TrackedDeletions(doc), [found])[0]
    if code is None:
        return None, False
    msg = (
        _SELECTION_UNRECORDED_REFUSAL_MESSAGES[code]
        if selection
        else UNRECORDED_REFUSAL_MESSAGES[code]
    )
    return make_tool_error(msg, code=code), False


def find_text_ranges(
    model: Any,
    search: str,
    limit: int | None = None,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
) -> list[dict[str, Any]]:
    """Find body occurrences of *search*, returning ``{"start": int, "end": int, "text": str}``
    dicts in ``get_content``'s ``document_length`` space.

    A failure (closed document or UNO error) propagates; it is not an empty hit list.
    ``limit is None`` means no cap.
    """
    sd = _search_descriptor(model, search, False, case_sensitive)
    body = model.getText()
    hits = (h for h in _iter_descriptor_hits(model, sd, TrackedDeletions(model)) if uno_same(h.getText(), body))
    matches: list[dict[str, Any]] = []
    taken = 0
    while limit is None or len(matches) < limit:
        # Each batch at least doubles what was read, so many unmeasurable hits cost few body walks.
        batch = list(islice(hits, None if limit is None else max(limit - len(matches), taken)))
        if not batch:
            break
        taken += len(batch)
        positions = [p for h in batch for p in (h.getStart(), h.getEnd())]
        text, offsets, _unused = read_visible_body(model, positions)
        for start, end in zip(offsets[::2], offsets[1::2], strict=True):
            if start is None or end is None:
                raise ToolExecutionError("Could not measure the offsets of a match.")
            # Skip zero-length visible spans (e.g. collapsed fields or anchors).
            if start < end:
                matches.append({"start": start, "end": end, "text": text[start:end]})
    return matches[:limit]


_REGEX_META_RE = re_mod.compile(r'([\\^$.|?*+()\[\]{}])')


def _expand_nfd_alternations(escaped: str) -> str:
    """Expand precomposed characters in an already-escaped regex to match NFC or NFD."""
    out: list[str] = []
    for ch in escaped:
        nfd = unicodedata.normalize("NFD", ch)
        if nfd != ch:
            nfd_escaped = _REGEX_META_RE.sub(r'\\\1', nfd)
            out.append(f"(?:{ch}|{nfd_escaped})")
        else:
            out.append(ch)
    return "".join(out)


def escape_for_lo_regex(s: str, *, fold: bool, allow_nfd: bool = False) -> str:
    """Escape regex characters and expand spaces; fold quotes and dashes when *fold* is True.

    Spaces always expand to HORIZONTAL_SPACE_CLASS+ because normalize_search_string_for_find
    collapsed horizontal whitespace in the needle. When *fold* is True, straight and curly
    quotes and hyphen/dash variants match interchangeably while keeping match length 1:1.
    When *allow_nfd* is True, precomposed characters also match their NFD decomposition.
    """
    s = s.translate(SPACE_NORMALIZE_MAP)
    escaped = _REGEX_META_RE.sub(r'\\\1', s)
    if allow_nfd:
        escaped = _expand_nfd_alternations(escaped)
    if fold:
        escaped = _SINGLE_QUOTE_RE.sub(lambda match: SINGLE_QUOTE_CLASS, escaped)
        escaped = _DOUBLE_QUOTE_RE.sub(lambda match: DOUBLE_QUOTE_CLASS, escaped)
        escaped = _DASH_RE.sub(lambda match: DASH_CLASS, escaped)
    return re_mod.sub(r' +', lambda match: HORIZONTAL_SPACE_CLASS + '+', escaped)


def _compare_normalize_with_spans(s: str, mode: MatchMode) -> tuple[str, list[tuple[int, int]]]:
    """Normalize *s* for paragraph-chain matching using the shared search-folding rules."""
    return _fold_with_spans(normalize_linebreaks(s), case_sensitive=mode.case_sensitive, folded=mode.folded)


def _paragraph_matches_part(
    para_text: str,
    part: str,
    mode: MatchMode,
    *,
    head: bool = False,
    tail: bool = False,
) -> tuple[bool, int | None]:
    """Compare a paragraph to a search part; return (ok, offset_len).

    *head*: part must match the start of the paragraph; offset_len is the visible end offset.
    *tail*: part must match the end; offset_len is the visible start offset.
    Neither flag: full paragraph must equal part (after normalize).
    """
    para_text = normalize_linebreaks(para_text)
    part = normalize_linebreaks(part)
    expected_norm, _expected_spans = _compare_normalize_with_spans(part, mode)
    actual_norm, spans = _compare_normalize_with_spans(para_text, mode)
    if head:
        start_idx = 1 if (not expected_norm.startswith(" ") and actual_norm.startswith(" ")) else 0
        if not actual_norm[start_idx:].startswith(expected_norm):
            return False, None
        if not expected_norm:
            return True, spans[start_idx - 1][1] if start_idx else 0
        return True, spans[start_idx + len(expected_norm) - 1][1]
    if tail:
        end_idx = len(actual_norm) - 1 if (not expected_norm.endswith(" ") and actual_norm.endswith(" ")) else len(actual_norm)
        if not actual_norm[:end_idx].endswith(expected_norm):
            return False, None
        if not expected_norm:
            return True, spans[end_idx][0] if end_idx < len(spans) else len(para_text)
        return True, spans[end_idx - len(expected_norm)][0]
    return actual_norm.strip(" ") == expected_norm.strip(" "), None


def _in_body(body: Any, rng: Any) -> bool:
    """True when *rng* lies in *body* or one of its tables (node order between its ends).

    Guards against LO 25.2.0-25.2.6 (tdf#168008) where ``compareRegionStarts`` does
    not throw for a range in another text (header, footer, or frame).
    """
    return uno_read(
        lambda: body.compareRegionStarts(body.getStart(), rng) >= 0
        and body.compareRegionStarts(rng, body.getEnd()) >= 0,
        False,
    )


def _starts_before(body: Any, left: Any, right: Any) -> bool:
    """True when *left* comes before *right* in LibreOffice's search order (body and its tables,
    then other texts). Two different texts outside the body have no order and return False."""
    in_l, in_r = _in_body(body, left), _in_body(body, right)
    if in_l != in_r:
        return in_l
    order = uno_read(lambda: body.compareRegionStarts(left, right), None) if in_l else None
    if order is None:
        order = uno_read(lambda: left.getText().compareRegionStarts(left, right), None)
    if order is not None:
        return order == 1
    return False


def _crossing_hits(doc: Any, sd: Any, deletions: TrackedDeletions, after: Any) -> deque[Any]:
    """Literal matches of *sd* that run across a pending deletion, body first."""
    pattern = re_mod.compile(
        sd.SearchString if sd.SearchRegularExpression else re_mod.escape(sd.SearchString),
        0 if sd.SearchCaseSensitive else re_mod.IGNORECASE,
    )
    body = doc.getText()
    hits = [h for h in deletions.crossing_matches(pattern) if after is None or not _starts_before(body, h, after)]
    # Redlines list headers and frames before the body (node order); the search lists the body first.
    hits.sort(key=lambda h: not _in_body(body, h))
    return deque(hits)


def _iter_descriptor_hits_with_text(
    doc: Any,
    sd: Any,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    literal: bool = True,
    with_text: bool = False,
) -> Iterator[tuple[Any, str | None]]:
    """Yield ``(hit, visible_or_none)`` for non-struck LO hits and literal crossing hits.

    Drops native hits when pending deletions (one or several together) leave no visible text.
    ``visible_or_none`` is None when no deletion overlaps *hit* or *with_text* is False for a
    crossing hit, avoiding discarded ``visible_text`` reads. *literal* is False for a caller's own
    regex: it is ICU syntax, which Python re cannot run.
    """
    crossing = _crossing_hits(doc, sd, deletions, after) if literal and deletions else deque()
    body = doc.getText() if crossing else None
    found = doc.findFirst(sd) if after is None else doc.findNext(after, sd)
    while found is not None:
        while crossing and _starts_before(body, crossing[0], found):
            h = crossing.popleft()
            yield h, (deletions.visible_text(h) if with_text else None)
        if not deletions.overlaps(found):
            yield found, None
        else:
            shown = deletions.visible_text(found)
            if shown:
                yield found, shown
        found = find_next_after_match(doc, found, sd)
    for h in crossing:
        yield h, (deletions.visible_text(h) if with_text else None)


def _iter_descriptor_hits(
    doc: Any,
    sd: Any,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    literal: bool = True,
) -> Iterator[Any]:
    """LibreOffice hits not wholly struck, plus literal matches that run across a deletion."""
    for hit, _shown in _iter_descriptor_hits_with_text(doc, sd, deletions, after=after, literal=literal):
        yield hit


def _lo_regex_descriptor(doc: Any, text: str, *, fold: bool, allow_nfd: bool = False) -> Any:
    sd = doc.createSearchDescriptor()
    sd.SearchRegularExpression = True
    sd.SearchString = escape_for_lo_regex(text, fold=fold, allow_nfd=allow_nfd)
    return sd


def _iter_lo_matches(
    doc: Any,
    candidate: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    allow_nfd: bool = False,
) -> Iterator[Any]:
    sd = _lo_regex_descriptor(doc, candidate, fold=mode.folded, allow_nfd=allow_nfd)
    sd.SearchCaseSensitive = mode.case_sensitive
    yield from _iter_descriptor_hits(doc, sd, deletions, after=after)


def _chain_hit_range(
    found: Any,
    parts: list[str],
    anchor_idx: int,
    mode: MatchMode,
    deletions: TrackedDeletions,
) -> Any | None:
    text = found.getText()

    anchor_cursor = text.createTextCursorByRange(found)
    anchor_cursor.gotoStartOfParagraph(False)
    anchor_cursor.gotoEndOfParagraph(True)
    anchor_para_text = get_string_without_tracked_deletions(anchor_cursor, deletions.state_at(anchor_cursor))

    is_anchor_first = anchor_idx == 0
    is_anchor_last = anchor_idx == len(parts) - 1

    ok, anchor_offset_len = _paragraph_matches_part(
        anchor_para_text,
        parts[anchor_idx],
        mode,
        head=is_anchor_last,
        tail=is_anchor_first
    )
    if not ok:
        return None

    first_start_cursor = None
    last_end_cursor = None

    def _edge(whole: Any, off: int | None, *, at_end: bool) -> Any:
        """Position of visible offset *off* in the paragraph that cursor *whole* spans."""
        para = next(iter_elements(whole.createEnumeration()), None)
        if para is None or off is None:
            # An empty paragraph after a table is not enumerated
            # (SwXParagraphEnumerationImpl::IgnoreLastElement, sw/source/core/unocore/unoobj2.cxx).
            return whole
        return visible_point_in_paragraph(
            para, off, opened=deletions.state_at(whole).in_delete, at_end=at_end
        )[0]

    if is_anchor_first:
        first_start_cursor = _edge(anchor_cursor, anchor_offset_len, at_end=False)
    if is_anchor_last:
        last_end_cursor = _edge(anchor_cursor, anchor_offset_len, at_end=True)

    forward_cursor = text.createTextCursorByRange(found)
    forward_cursor.gotoRange(found.getEnd(), False)

    for i in range(anchor_idx + 1, len(parts)):
        if not forward_cursor.gotoNextParagraph(False):
            return None

        check_cursor = text.createTextCursorByRange(forward_cursor)
        check_cursor.gotoEndOfParagraph(True)
        para_text = get_string_without_tracked_deletions(check_cursor, deletions.state_at(check_cursor))

        is_last = i == len(parts) - 1
        ok, offset_len = _paragraph_matches_part(para_text, parts[i], mode, head=is_last)
        if not ok:
            return None
        if is_last:
            last_end_cursor = _edge(check_cursor, offset_len, at_end=True)

    backward_cursor = text.createTextCursorByRange(found)
    backward_cursor.gotoRange(found.getStart(), False)

    for i in range(anchor_idx - 1, -1, -1):
        if not backward_cursor.gotoPreviousParagraph(False):
            return None

        check_cursor = text.createTextCursorByRange(backward_cursor)
        check_cursor.gotoEndOfParagraph(True)
        para_text = get_string_without_tracked_deletions(check_cursor, deletions.state_at(check_cursor))

        is_first = i == 0
        ok, offset_len = _paragraph_matches_part(para_text, parts[i], mode, tail=is_first)
        if not ok:
            return None
        if is_first:
            first_start_cursor = _edge(check_cursor, offset_len, at_end=False)

    start_range = first_start_cursor.getStart() if first_start_cursor else found.getStart()
    # Both edges are collapsed positions; an empty paragraph's cursor is too.
    end_range = last_end_cursor.getEnd() if last_end_cursor else found.getEnd()

    # Same-text combine failures propagate as UNO errors. Ranges in different
    # XText objects are skipped without counting as a dropped hit.
    if uno_same(start_range.getText(), end_range.getText()):
        result_range = text.createTextCursorByRange(start_range)
        result_range.gotoRange(end_range, True)
        # gotoNextParagraph steps over a table, and the visible text of the range has the table's
        # cells between the parts; a replace would delete the table.
        if any(is_text_table(el) for el in iter_elements(result_range.createEnumeration())):
            return None
        return result_range

    log.debug("_chain_hit_range: chain crosses XText; no single range")
    return None


def _iter_chain_matches(
    doc: Any,
    parts: list[str],
    anchor_idx: int,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    allow_nfd: bool = False,
) -> Iterator[Any]:
    """Iterate matches across paragraph breaks via anchor search and chaining."""
    sd = _lo_regex_descriptor(doc, parts[anchor_idx], fold=mode.folded, allow_nfd=allow_nfd)
    sd.SearchCaseSensitive = mode.case_sensitive
    for found in _iter_descriptor_hits(doc, sd, deletions, after=after):
        match_range = _chain_hit_range(found, parts, anchor_idx, mode, deletions)
        if match_range is not None:
            yield match_range


def _anchor_index(parts: list[str]) -> int:
    for idx, part in enumerate(parts):
        if part.strip():
            return idx
    return -1


def _iter_searchable_xtexts(doc: Any) -> Iterator[Any]:
    """Yield every Writer XText searched by ``findFirst``: body, frames/text boxes, headers/footers, and notes."""
    body = uno_read(doc.getText, None)
    if body is not None:
        yield body
    try:
        frames = doc.getTextFrames()
        for name in iter_text_frame_names(doc):
            try:
                xtext = frames.getByName(name).getText()
            except Exception as exc:
                reraise_if_disposed(exc)
                log.warning("_iter_searchable_xtexts: failed to read text frame %r: %s", name, exc)
                continue
            if xtext is not None:
                yield xtext
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning("_iter_searchable_xtexts: failed to enumerate text frames: %s", exc)
    seen_hf: list[Any] = []
    for _style, _region, xtext in _iter_header_footer_texts(doc):
        if any(uno_read(lambda s=s, x=xtext: uno_same(s, x), False) for s in seen_hf):
            continue
        seen_hf.append(xtext)
        yield xtext
    for get_notes in (lambda: doc.getFootnotes(), lambda: doc.getEndnotes()):
        try:
            coll = get_notes()
            note_indices = range(coll.getCount())
        except Exception as exc:
            reraise_if_disposed(exc)
            log.warning("_iter_searchable_xtexts: failed to read note collection: %s", exc)
            continue
        for idx in note_indices:
            try:
                xtext = coll.getByIndex(idx).getText()
            except Exception as exc:
                reraise_if_disposed(exc)
                log.warning("_iter_searchable_xtexts: failed to read note %d: %s", idx, exc)
                continue
            if xtext is not None:
                yield xtext


@dataclass(frozen=True)
class _VisiblePara:
    """Cached visible text and deletion state for one non-empty Writer paragraph."""

    para: Any
    text: str
    has_deletion: bool
    opened: bool


class _VisibleParagraphCache:
    """Lazy, reusable per-paragraph visible-text cache across search modes and needle variants."""

    def __init__(self, doc: Any, deletions: TrackedDeletions) -> None:
        self._doc: Any = doc
        self._deletions: TrackedDeletions = deletions
        self._cached: list[_VisiblePara] = []
        self._stream: Iterator[_VisiblePara] | None = None
        self._exhausted: bool = False

    def _scan(self) -> Iterator[_VisiblePara]:
        deletions = self._deletions
        for xtext in _iter_searchable_xtexts(self._doc):
            for para, _unused_state in iter_xtext_paragraphs(xtext, DeletionState()):
                has_deletion = bool(deletions) and deletions.overlaps(para)
                if has_deletion:
                    state = deletions.state_at(para)
                    opened = state.in_delete
                    raw_text = get_string_without_tracked_deletions(para, state)
                else:
                    opened = False
                    raw_text = uno_read(para.getString, "")
                if not raw_text:
                    continue
                yield _VisiblePara(
                    para=para,
                    text=normalize_linebreaks(raw_text),
                    has_deletion=has_deletion,
                    opened=opened,
                )

    def __iter__(self) -> Iterator[_VisiblePara]:
        idx = 0
        while True:
            if idx < len(self._cached):
                yield self._cached[idx]
                idx += 1
                continue
            if self._exhausted:
                return
            if self._stream is None:
                self._stream = self._scan()
            nxt = next(self._stream, None)
            if nxt is None:
                self._exhausted = True
                return
            self._cached.append(nxt)
            yield nxt
            idx += 1


def _paragraph_visible_match_range(
    para: Any,
    para_text: str,
    raw_start: int,
    raw_end: int,
    *,
    has_deletion: bool,
    opened: bool,
    deletions: TrackedDeletions,
) -> Any | None:
    """Build a UNO range over ``[raw_start, raw_end)`` in *para*'s visible text, or None if indivisible."""
    text = para.getText()
    if not has_deletion and raw_start == 0 and raw_end == len(para_text):
        # Use paragraph bounds directly so leading/trailing zero-width objects (anchors, frames,
        # content controls) stay inside the range; otherwise a block write whose HTML re-emits
        # those anchors would duplicate them or leave orphans outside the replaced range.
        cur = text.createTextCursorByRange(para.getStart())
        cur.gotoRange(para.getEnd(), True)
        return cur
    start_pos, actual_start = visible_point_in_paragraph(para, raw_start, opened=opened, at_end=False)
    end_pos, actual_end = visible_point_in_paragraph(para, raw_end, opened=opened, at_end=True)
    if actual_start != raw_start or actual_end != raw_end:
        return None
    cur = text.createTextCursorByRange(start_pos)
    cur.gotoRange(end_pos, True)
    if has_deletion and not deletions.visible_text(cur):
        return None
    return cur


def _iter_visible_paragraph_matches(
    doc: Any,
    search_string: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    visible_cache: _VisibleParagraphCache,
) -> Iterator[Any]:
    """Match *search_string* against each paragraph's visible text when LO search misses non-text objects.

    ``lcl_CleanStr`` (``sw/source/core/crsr/findtxt.cxx:269-323``) keeps or drops the
    placeholder character instead of expanding the object's visible text, so LibreOffice's
    ``findFirst`` cannot match across inline fields, frames, footnotes, or content controls.
    """
    needle_norm, _needle_spans = _compare_normalize_with_spans(search_string, mode)
    if not needle_norm:
        return
    step = len(needle_norm)
    multiline = "\n" in search_string
    body = uno_read(doc.getText, None) if after is not None else None
    for entry in visible_cache:
        if multiline and "\n" not in entry.text:
            continue
        actual_norm, spans = _fold_with_spans(
            entry.text, case_sensitive=mode.case_sensitive, folded=mode.folded
        )
        pos = 0
        while True:
            idx = actual_norm.find(needle_norm, pos)
            if idx == -1:
                break
            pos = idx + step
            raw_start = spans[idx][0]
            raw_end = spans[idx + step - 1][1]
            hit = uno_read(
                lambda p=entry.para, pt=entry.text, rs=raw_start, re_=raw_end, hd=entry.has_deletion, op=entry.opened: (
                    _paragraph_visible_match_range(
                        p, pt, rs, re_, has_deletion=hd, opened=op, deletions=deletions
                    )
                ),
                None,
            )
            if hit is None:
                continue
            if after is not None and body is not None and _starts_before(body, hit, after):
                continue
            yield hit


def _iter_visible_chain_matches(
    doc: Any,
    parts: list[str],
    anchor_idx: int,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    visible_cache: _VisibleParagraphCache,
) -> Iterator[Any]:
    """Iterate cross-paragraph chain matches anchored via visible paragraph text."""
    for found in _iter_visible_paragraph_matches(
        doc, parts[anchor_idx], mode, deletions, after=after, visible_cache=visible_cache
    ):
        match_range = _chain_hit_range(found, parts, anchor_idx, mode, deletions)
        if match_range is not None:
            yield match_range


def _literal_sources(
    doc: Any,
    search_string: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any,
    *,
    visible_cache: _VisibleParagraphCache,
    allow_nfd: bool = False,
) -> Iterator[Iterator[Any]]:
    """Yield lazy match iterators in priority order: typed literal, paragraph chain, collapsed, then visible-text fallbacks.

    When LO native search misses a passage containing non-text objects or soft line breaks,
    the visible-text fallbacks allow plain-text edits to apply around those objects (guarded by
    ``replace_preserving_format``) while HTML block writes over uncarried objects refuse with
    ``OBJECT_IN_REPLACE_RANGE`` / ``OBJECT_IN_ANCHOR_RANGE`` instead of returning not-found.
    """
    yield _iter_lo_matches(doc, search_string, mode, deletions, after=after, allow_nfd=allow_nfd)

    parts = search_string.split("\n")
    anchor_idx = _anchor_index(parts) if len(parts) > 1 else -1
    if len(parts) > 1:
        if anchor_idx != -1:
            yield _iter_chain_matches(doc, parts, anchor_idx, mode, deletions, after=after, allow_nfd=allow_nfd)

        collapsed = re_mod.sub(r" +", " ", search_string.replace("\n", " "))
        if collapsed.strip() and collapsed != search_string:
            yield _iter_lo_matches(doc, collapsed, mode, deletions, after=after, allow_nfd=allow_nfd)

    if not allow_nfd:
        # _fold_with_spans already NFC-normalizes both sides, so skip repeating on the allow_nfd pass.
        # Runs for multi-line needles too because a single paragraph holding a soft LINE_BREAK can match
        # (paragraphs without "\n" are skipped before folding).
        yield _iter_visible_paragraph_matches(
            doc, search_string, mode, deletions, after=after, visible_cache=visible_cache
        )
        if anchor_idx != -1:
            yield _iter_visible_chain_matches(
                doc, parts, anchor_idx, mode, deletions, after=after, visible_cache=visible_cache
            )


def iter_literal_ranges(
    doc: Any,
    search_string: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    all_candidates: bool = False,
    *,
    allow_nfd: bool = False,
    visible_cache: _VisibleParagraphCache | None = None,
) -> Iterator[Any]:
    """Iterate matches in document order for one MatchMode pass.

    Sources run in order: typed needle, cross-paragraph chain (for multi-line
    needles), then newline-collapsed needle (HTML wrap artifact), then visible-text
    fallbacks. The chain goes before the collapsed form because otherwise a
    heading-plus-paragraph needle lands on a one-paragraph phrase earlier in the
    document. When all_candidates is False, stops after the first source that
    yields a match. When True (e.g. for anchor end searches), yields hits across
    all sources so downstream filtering can find matches in the target text
    container or boundary.

    Not for whole-document replace: use apply_content(target='full_document') instead
    of passing the entire body as old_content.
    """
    if not search_string:
        return
    # Windows UNO getString() emits CRLF paragraph separators; normalize so
    # candidate generation and "\n" paragraph splitting never leave trailing "\r".
    search_string = normalize_linebreaks(search_string)
    cache = visible_cache if visible_cache is not None else _VisibleParagraphCache(doc, deletions)

    for source in _literal_sources(
        doc, search_string, mode, deletions, after, allow_nfd=allow_nfd, visible_cache=cache
    ):
        matched = False
        for hit in source:
            matched = True
            yield hit
        if matched and not all_candidates:
            return


def _literal_needle_variants(search_string: str) -> list[tuple[str, bool, bool]]:
    """Return ordered ``(needle, allow_nfd, decoded_entities)`` fallbacks: literal, entity-decoded, then NFD-tolerant."""
    candidates: list[tuple[str, bool]] = [(search_string, False)]
    if "&" in search_string:
        decoded = html_import_styles.decode_complete_character_references(search_string)
        if decoded != search_string:
            decoded_norm = normalize_search_string_for_find(decoded)
            if decoded_norm and decoded_norm != search_string:
                candidates.append((decoded_norm, True))
    variants: list[tuple[str, bool, bool]] = [(cand, False, is_dec) for cand, is_dec in candidates]
    for cand, is_dec in candidates:
        if unicodedata.normalize("NFD", cand) != cand:
            variants.append((cand, True, is_dec))
    return variants


def find_literal_ranges(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
    limit: int = MAX_SEARCH_REPLACEMENTS,
    keep: Callable[[Any], bool] | None = None,
) -> tuple[list[Any], MatchMode]:
    """Run the MatchMode ladder for *search_string* and return (hits, winning_mode).

    Tries each mode in match_modes(search_string, case_sensitive) until one yields
    at least one hit (after optional *keep* filtering), capped at *limit*. When the
    literal needle misses, retries with HTML character references decoded (for excerpts
    copied from get_content such as ``R&amp;D`` or ``&lt;u&gt;``) and with NFC/NFD
    decomposition alternations. On a total miss, returns ([], modes[-1]).
    """
    deletions = TrackedDeletions(doc)
    visible_cache = _VisibleParagraphCache(doc, deletions)
    last_mode = match_modes(search_string, case_sensitive)[-1]
    for candidate, allow_nfd, is_decoded in _literal_needle_variants(search_string):
        modes = match_modes(candidate, case_sensitive)
        last_mode = modes[-1]
        for mode in modes:
            hits_iter = iter_literal_ranges(
                doc, candidate, mode, deletions, allow_nfd=allow_nfd, visible_cache=visible_cache
            )
            if keep is not None:
                hits_iter = filter(keep, hits_iter)
            hits = list(islice(hits_iter, limit))
            if hits:
                return hits, MatchMode(mode.case_sensitive, mode.folded, decoded_entities=is_decoded)
    return [], last_mode


def find_first_range(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
) -> Any:
    """First match in document order; native search with newline chaining."""
    hits = find_literal_ranges(doc, search_string, case_sensitive=case_sensitive, limit=1)[0]
    return hits[0] if hits else None


def find_all_ranges(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
) -> list[Any]:
    """All occurrences, capped at MAX_SEARCH_REPLACEMENTS."""
    return find_literal_ranges(doc, search_string, case_sensitive=case_sensitive)[0]


def find_occurrence_range(
    doc: Any,
    text: str,
    *,
    occurrence: int = 0,
    case_sensitive: bool | None = None,
) -> tuple[Any | None, MatchMode]:
    """Find the occurrence-th match using the literal MatchMode ladder.

    Raises OccurrenceOutOfRange if matches exist in the winning pass but occurrence is out of range.
    Returns (None, last_mode) if no matches are found.
    """
    search_string = normalize_search_string_for_find(text)
    if not search_string:
        return None, match_modes("", case_sensitive)[-1]

    hits, mode = find_literal_ranges(
        doc,
        search_string,
        case_sensitive=case_sensitive,
        limit=occurrence + 1,
    )
    if not hits:
        return None, mode
    if occurrence >= len(hits):
        raise OccurrenceOutOfRange(
            f"occurrence {occurrence} out of range (found {len(hits)} match(es), use 0..{len(hits) - 1}).",
            mode,
        )
    return hits[occurrence], mode


def occurrence_range_or_error(
    doc: Any,
    text: str,
    raw_occurrence: Any,
    *,
    case_sensitive: bool | None = None,
    subject: str,
) -> tuple[Any | None, dict[str, Any] | None, MatchMode]:
    """Resolve the occurrence-th body match of *text* for a tool.

    Returns (range, None, mode) on a hit, else (None, payload, mode): INVALID_PARAM for
    a bad occurrence, OCCURRENCE_OUT_OF_RANGE when there are fewer matches, or the
    search-miss payload from build_search_not_found_response (subject names the
    tool parameter in the sentence). Callers add their own top-level fields.
    """
    last_mode = match_modes(text, case_sensitive)[-1]
    occurrence, occ_err = parse_non_negative_int(raw_occurrence)
    if occ_err:
        return None, make_tool_error(occ_err, code="INVALID_PARAM"), last_mode
    occurrence = 0 if occurrence is None else occurrence
    try:
        found, mode = find_occurrence_range(doc, text, occurrence=occurrence, case_sensitive=case_sensitive)
    except OccurrenceOutOfRange as exc:
        return None, make_tool_error(str(exc), code="OCCURRENCE_OUT_OF_RANGE"), exc.mode
    if found is None:
        return None, build_search_not_found_response(doc, text, case_sensitive=case_sensitive, subject=subject), mode
    return found, None, mode


def _miss_kind(saw_different_text: bool) -> AnchorMissKind:
    return "different_text" if saw_different_text else "end"


def pick_end_after_start(
    start: Any, ends: Iterator[Any] | Iterable[Any]
) -> tuple[Any | None, AnchorMissKind | None]:
    """Select the first valid end match for *start* and combine them into a single cursor.

    Walks candidate end matches in the same XText as *start*. A candidate starting at or after
    ``start.getEnd()`` wins directly. A candidate starting inside *start* (``S0 <= E0 < S1``)
    is handled without jumping to a later occurrence:
    - exact same span as *start* (``E0 == S0 and E1 == S1``): skipped so identical anchors
      reach the next occurrence;
    - overlapping and extending to or past ``start.getEnd()`` (``E1 >= S1``): accepted as
      ``[S0, E1]``;
    - ending strictly before ``start.getEnd()`` (``E1 < S1``): refused with ``'overlap'``.
    Candidates starting before ``start.getStart()`` (e.g. backward chaining) are skipped.
    Candidates in a different XText are skipped, returning ``'different_text'`` if none match.
    """
    boundary_start = start.getStart()
    boundary_end = start.getEnd()
    bound_text = uno_read(lambda: boundary_end.getText(), None)
    saw_different_text = False
    for end in ends:
        cand_text = uno_read(lambda: end.getText(), None)
        if cand_text is None or bound_text is None or not uno_read(lambda: uno_same(cand_text, bound_text), False):
            saw_different_text = True
            continue
        end_start = end.getStart()
        e0_vs_s1 = uno_read(lambda: cand_text.compareRegionStarts(end_start, boundary_end), None)
        if e0_vs_s1 is None:
            continue
        if e0_vs_s1 == 1:
            e0_vs_s0 = uno_read(lambda: cand_text.compareRegionStarts(end_start, boundary_start), None)
            if e0_vs_s0 is None or e0_vs_s0 == 1:
                continue
            e1_vs_s1 = uno_read(lambda: cand_text.compareRegionStarts(end.getEnd(), boundary_end), None)
            if e1_vs_s1 is None:
                continue
            if e0_vs_s0 == 0 and e1_vs_s1 == 0:
                continue
            if e1_vs_s1 == 1:
                return None, "overlap"
        text = start.getText()
        cursor = text.createTextCursorByRange(boundary_start)
        cursor.gotoRange(end.getEnd(), True)
        return cursor, None
    return None, _miss_kind(saw_different_text)


def find_anchor_span(
    doc: Any,
    start_string: str,
    end_string: str,
    *,
    occurrence: int = 0,
    case_sensitive: bool | None = None,
) -> tuple[Any | None, AnchorMissKind | None, MatchMode]:
    """Find a range spanning from start_anchor through end_anchor.

    The end search starts at ``start.getStart()`` so an end anchor that overlaps *start* and
    ends at or after ``start.getEnd()`` closes the span on that same passage rather than jumping
    to a later occurrence; when both anchors match the exact same span, the search advances to
    the next occurrence after ``start.getEnd()``. An end anchor ending strictly inside *start*
    returns ``'overlap'``. If *occurrence* is out of range, ``OccurrenceOutOfRange`` propagates.
    Returns ``(cursor, None, mode)`` or ``(None, 'start' | 'end' | 'different_text' | 'overlap', mode)``.
    """
    start, start_mode = find_occurrence_range(
        doc,
        start_string,
        occurrence=occurrence,
        case_sensitive=case_sensitive,
    )
    if start is None:
        return None, "start", start_mode

    deletions = TrackedDeletions(doc)
    visible_cache = _VisibleParagraphCache(doc, deletions)
    saw_different_text = False
    last_end = match_modes(end_string, case_sensitive)[-1]
    last_decoded = False
    for candidate, allow_nfd, is_decoded in _literal_needle_variants(end_string):
        end_modes = match_modes(candidate, case_sensitive)
        last_end = end_modes[-1]
        last_decoded = is_decoded
        for mode in end_modes:
            ends = iter_literal_ranges(
                doc,
                candidate,
                mode,
                deletions,
                after=start.getStart(),
                all_candidates=True,
                allow_nfd=allow_nfd,
                visible_cache=visible_cache,
            )
            cursor, kind = pick_end_after_start(start, ends)
            if cursor is not None or kind == "overlap":
                combined = MatchMode(
                    start_mode.case_sensitive and mode.case_sensitive,
                    start_mode.folded or mode.folded,
                    decoded_entities=start_mode.decoded_entities or is_decoded,
                )
                return cursor, kind, combined
            if kind == "different_text":
                saw_different_text = True

    combined_miss = MatchMode(
        start_mode.case_sensitive and last_end.case_sensitive,
        start_mode.folded or last_end.folded,
        decoded_entities=start_mode.decoded_entities or last_decoded,
    )
    return None, _miss_kind(saw_different_text), combined_miss


def _safe_name(obj: Any) -> str:
    name = uno_read(lambda: obj.getName(), FAILED)
    if name is not FAILED:
        return name
    return uno_read(lambda: getattr(obj, "Name", "") or "", "")


def _prop(obj: Any, name: str) -> Any:
    value = uno_read(lambda: obj.getPropertyValue(name), FAILED)
    return getattr(obj, name, None) if value is FAILED else value


def _cell_name(cur: Any, text: Any) -> str:
    # A non-string CellName must not become location text.
    for obj in (text, cur, _prop(cur, "Cell")):
        v = _prop(obj, "CellName")
        if isinstance(v, str) and v:
            return v
    return _safe_name(_prop(cur, "Cell"))


# A region that is off reads as None; Left, Right, and First return the shared
# text when their *IsShared flag is on (sw/source/core/unocore/unostyle.cxx:
# lcl_makeHeaderFooter / SwXHeadFootText::CreateXHeadFootText).
_HEADER_FOOTER_TEXT_PROPS: tuple[tuple[str, str], ...] = (
    ("HeaderText", "header"), ("HeaderTextLeft", "header"), ("HeaderTextRight", "header"),
    ("HeaderTextFirst", "first-page header"),
    ("FooterText", "footer"), ("FooterTextLeft", "footer"), ("FooterTextRight", "footer"),
    ("FooterTextFirst", "first-page footer"),
)


def _iter_header_footer_texts(doc: Any) -> Iterator[tuple[Any, str, Any]]:
    """Yield (page_style, region_label, xtext) for enabled header/footer regions on in-use page styles."""
    try:
        styles = doc.getStyleFamilies().getByName("PageStyles")
        for i in range(int(styles.getCount())):
            st = styles.getByIndex(i)
            try:
                if not st.isInUse():
                    continue
            except Exception as exc:
                reraise_if_disposed(exc)
                log.debug("_iter_header_footer_texts: isInUse failed", exc_info=True)
            for attr, region in _HEADER_FOOTER_TEXT_PROPS:
                try:
                    xtext = getattr(st, attr, None)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("_iter_header_footer_texts: %s unreadable: %s", attr, exc)
                    continue
                if xtext is not None:
                    yield st, region, xtext
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("_iter_header_footer_texts: page-style walk failed", exc_info=True)


def _find_page_style_label(doc: Any, text_obj: Any) -> str | None:
    for st, region, region_text in _iter_header_footer_texts(doc):
        if uno_same(region_text, text_obj):
            name = _safe_name(st)
            return "%s (page style '%s')" % (region, name) if name else region
    return None


def _header_footer_label(text_obj: Any, doc: Any, label_cache: dict[int, str] | None = None) -> str | None:
    """ImplementationName == "SwXHeadFootText" is the discriminator because header/footer text
    is its own XText and there is no header/footer service to query. Body, cells, and frames use
    other implementation names.
    """
    if uno_read(lambda: getattr(text_obj, "ImplementationName", "") != "SwXHeadFootText", True):
        return None
    if label_cache is not None:
        key = id(text_obj)
        if key in label_cache:
            return label_cache[key]
    result = _find_page_style_label(doc, text_obj)
    if result is None:
        result = "header or footer"
    if label_cache is not None:
        label_cache[id(text_obj)] = result
    return result


def _text_and_cursor(found: Any) -> tuple[Any, Any]:
    """*found*'s XText and a cursor at its start."""
    text = found.getText()
    return text, text.createTextCursorByRange(found.getStart())


def document_has_indexes(doc: Any) -> bool:
    """True when *doc* has a document index such as a TOC (``is True`` keeps a test mock from counting)."""
    return uno_read(lambda: doc.getDocumentIndexes().hasElements() is True, False)


def describe_match_location(
    found: Any, doc: Any, label_cache: dict[int, str] | None = None, *, has_indexes: bool | None = None,
) -> str:
    """Where *found* sits: a table cell, text box, index, footnote or endnote, header or footer, or body.

    *has_indexes* is ``document_has_indexes(doc)``, passed by ``LocationLabeler`` so a long hit
    list reads it once; without it each call reads it.
    """
    got = uno_read(lambda: _text_and_cursor(found), None)
    if got is None:
        return "body"
    text, cur = got
    tt = uno_read(lambda: cur.getPropertyValue("TextTable"), None)
    if tt is not None:
        tname = _safe_name(tt)
        cname = _cell_name(cur, text)
        if tname and cname:
            return "table '%s' cell %s" % (tname, cname)
        return "table '%s'" % tname if tname else "a table"
    tf = uno_read(lambda: cur.getPropertyValue("TextFrame"), None)
    if tf is not None:
        name = _safe_name(tf)
        return "text box '%s'" % name if name else "a text box"
    # search lists index rows, but apply_content does not count them as occurrences; the label
    # tells the model which hits those are.
    if has_indexes is None:
        has_indexes = document_has_indexes(doc)
    if has_indexes:
        index = html_import.enclosing_index(cur)
        if index is not None:
            name = _safe_name(index)
            return "index '%s'" % name if name else "an index"
    # A note's text is the SwXFootnote itself (SwXFootnote::getImplementationName,
    # sw/source/core/unocore/unoftn.cxx), so one read tells a note from body text. An endnote
    # also supports com.sun.star.text.Endnote (g_ServicesFootnote in the same file).
    if uno_read(lambda: text.getImplementationName() == "SwXFootnote", False):
        kind = "endnote" if supports_service(text, "com.sun.star.text.Endnote") else "footnote"
        mark = uno_read(lambda: text.getAnchor().getString().strip(), "")
        return "%s %s" % (kind, mark) if mark else "a %s" % kind
    hf = _header_footer_label(text, doc, label_cache=label_cache)
    if hf:
        return hf
    return "body"


class LocationLabeler:
    """Labels match locations (body, table cell, text box, index, footnote, header/footer) with cached lookups."""

    doc: Any
    _cache: dict[int, str]
    _has_indexes: bool | None

    def __init__(self, doc: Any) -> None:
        self.doc = doc
        self._cache = {}
        self._has_indexes = None

    def describe(self, found: Any) -> str:
        if self._has_indexes is None:
            self._has_indexes = document_has_indexes(self.doc)
        return describe_match_location(found, self.doc, label_cache=self._cache, has_indexes=self._has_indexes)


def enclosing_paragraph_text(found: Any, deletions: TrackedDeletions) -> str:
    def paragraph() -> str:
        _text, cur = _text_and_cursor(found)
        cur.gotoStartOfParagraph(False)
        cur.gotoEndOfParagraph(True)
        return get_string_without_tracked_deletions(cur, deletions.state_at(cur))

    para = uno_read(paragraph, FAILED)
    if para is not FAILED:
        return para
    return uno_read(lambda: found.getString(), "")


def iter_draw_shapes(container: Any) -> Iterator[Any]:
    n = uno_read(lambda: int(container.getCount()), FAILED)
    if n is FAILED:
        return
    for i in range(n):
        try:
            shape = container.getByIndex(i)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("iter_draw_shapes: getByIndex(%s) failed", i, exc_info=True)
            continue
        if is_group(shape):
            yield from iter_draw_shapes(shape)
        else:
            yield shape


def shape_is_text_box(shape: Any) -> bool:
    return uno_read(lambda: bool(shape.getPropertyValue("TextBox")), False)


def text_box_frame(shape: Any) -> Any | None:
    """The hidden TextFrame holding a Word-style text box's text, or None for any other shape.

    A Word text box is a draw shape whose text lives in a hidden TextFrame (the shape's
    TextBoxContent). getTextFrames() hides those frames from getElementNames() but still
    serves them by name (sw/source/core/unocore/unocoll.cxx:SwXFrames::getByName vs
    SwXFrameEnumeration). Fly entries on the draw page have no TextBox property.
    """
    if shape_is_text_box(shape):
        return shape.getPropertyValue("TextBoxContent")
    return None


def shape_text_boxes(index: int, shape: Any) -> Iterator[tuple[int | str, Any, Any]]:
    """(address, shape, hidden TextFrame) for a page-level shape that is a Word text box, or for each one inside a group."""
    frame = text_box_frame(shape)
    if frame is not None:
        yield index, shape, frame
    elif is_group(shape):
        for address, child, _parent in iter_shape_addresses(shape, base=str(index)):
            frame = text_box_frame(child)
            if frame is not None:
                yield address, child, frame


def text_box_shapes(doc: Any) -> list[tuple[int | str, Any, str]]:
    """(address, shape, frame name) for every Word text box, including those inside groups.

    The address is the draw-page index, or a dotted path for a group child, as shape_upsert takes it.
    """
    page = doc.getDrawPage()
    boxes: list[tuple[int | str, Any, str]] = []
    for i in range(page.getCount()):
        for address, shape, frame in shape_text_boxes(i, page.getByIndex(i)):
            boxes.append((address, shape, frame.getName()))
    return boxes


def iter_text_frame_names(doc: Any) -> Iterator[str]:
    """Names of every text frame including Word text boxes, all served by getTextFrames().getByName()."""
    yield from doc.getTextFrames().getElementNames()
    for _idx, _shape, name in text_box_shapes(doc):
        yield name


def _lower_with_origins(text: str) -> tuple[str, list[int]]:
    lowered_chars: list[str] = []
    origins: list[int] = []
    for orig_idx, ch in enumerate(text):
        lowered = ch.lower()
        lowered_chars.append(lowered)
        origins.extend([orig_idx] * len(lowered))
    return "".join(lowered_chars), origins


def _regex_find_hits(pattern: str, text: str, flags: int) -> list[tuple[int, int]]:
    """Python re on shape/comment text, off the LibreOffice main thread.

    Catastrophic backtracking cannot be killed. A dedicated daemon is required:
    the shared pool joins workers with no timeout at shutdown, so a stuck re
    would hang process exit. One in-flight pattern at a time; a second call
    while the first is still running returns no hits instead of starting
    another thread.
    """
    global _shape_regex_inflight
    inflight = _shape_regex_inflight
    if inflight is not None and inflight.is_alive():
        log.warning("_regex_find_hits: regex still running; skipping")
        return []
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            box["hits"] = [(m.start(), m.end()) for m in re_mod.finditer(pattern, text, flags) if m.group(0)]
        except Exception as exc:
            box["err"] = exc

    handle = run_in_background(_run, name="shape-text-regex", dedicated=True)
    _shape_regex_inflight = handle
    handle.join(_SHAPE_REGEX_TIMEOUT_SEC)
    if handle.is_alive():
        log.warning("_regex_find_hits: regex exceeded %ss", _SHAPE_REGEX_TIMEOUT_SEC)
        return []
    err = box.get("err")
    if err is not None:
        log.debug("_regex_find_hits: regex match failed", exc_info=err)
        return []
    return box["hits"]


def iter_shape_text_spans(
    shape_text: str,
    pattern: str,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
    *,
    use_regex: bool = False,
) -> Iterator[tuple[int, int]]:
    """Yield [start, end) character offset spans of pattern in shape_text.

    Literal search folds typographic quotes via _SHAPE_QUOTE_FOLD.
    Offsets index the original shape_text string.
    """
    if not shape_text or not pattern:
        return
    if use_regex:
        flags = 0 if case_sensitive else re_mod.IGNORECASE
        yield from _regex_find_hits(pattern, shape_text, flags)
        return
    if case_sensitive:
        hay = shape_text.translate(_SHAPE_QUOTE_FOLD)
        needle = pattern.translate(_SHAPE_QUOTE_FOLD)

        def span_for_idx(idx: int) -> tuple[int, int]:
            return idx, idx + len(pattern)
    else:
        hay, origins = _lower_with_origins(shape_text)
        hay = hay.translate(_SHAPE_QUOTE_FOLD)
        needle = pattern.lower().translate(_SHAPE_QUOTE_FOLD)

        def span_for_idx(idx: int) -> tuple[int, int]:
            return origins[idx], origins[idx + len(needle) - 1] + 1

    step = len(needle)
    idx = hay.find(needle)
    while idx != -1:
        yield span_for_idx(idx)
        idx = hay.find(needle, idx + step)


def shape_text_span(
    shape_text: str,
    pattern: str,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
    *,
    use_regex: bool = False,
) -> tuple[int, int] | None:
    """Return the [start, end) character offset span of pattern in shape_text, or None.

    Literal search folds typographic quotes via _SHAPE_QUOTE_FOLD.
    Offsets index the original shape_text string.
    """
    return next(
        iter_shape_text_spans(
            shape_text, pattern, case_sensitive=case_sensitive, use_regex=use_regex
        ),
        None,
    )


def replace_text_in_shape(
    shape: Any,
    old: str,
    new: str,
    *,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
    use_regex: bool = False,
) -> bool:
    """Replace the first occurrence of *old* with *new* inside a drawing shape's own text,
    preserving the formatting of the surrounding text via a text cursor. Returns True on success.

    Uses character-offset navigation (goRight) which aligns with getString() for single-paragraph
    shape text (the common case for callouts / text boxes). Returns False on an ordinary UNO failure;
    a disposed document propagates."""
    try:
        xtext = shape.getText()
        s = xtext.getString()
    except Exception as exc:
        reraise_if_disposed(exc, object_type="Text")
        return False
    span = shape_text_span(s, old, case_sensitive=case_sensitive, use_regex=use_regex)
    if span is None:
        return False
    start, end = span
    # goRight counts UTF-16 code units, while str offsets count code points. Convert so astral
    # characters (emoji, rare CJK) in the shape text don't misalign the selection / corrupt text.
    left_units = len(s[:start].encode("utf-16-le")) // 2
    old_units = len(s[start:end].encode("utf-16-le")) // 2
    try:
        cursor = xtext.createTextCursorByRange(xtext.getStart())
        if left_units:
            cursor.goRight(left_units, False)
        cursor.goRight(old_units, True)
        if "\xa0" in new:
            prev_char = "" if start == 0 or s[start - 1] == "\n" else s[start - 1]
            new = html_import.normalize_replaced_nbsp(s[start:end], new, prev_char=prev_char)
        cursor.setString(new)
        return True
    except Exception as exc:
        reraise_if_disposed(exc, object_type="Text")
        return False


def shape_text_hits(shape_text: str, pattern: str, use_regex: bool, case_sensitive: bool) -> list[str]:
    return [
        shape_text[start:end]
        for start, end in iter_shape_text_spans(
            shape_text, pattern, case_sensitive=case_sensitive, use_regex=use_regex
        )
    ]


def iter_floating_shape_texts(doc: Any) -> Iterator[tuple[Any, str]]:
    """Yield ``(shape, text)`` for each draw-page shape the text-model search cannot reach.

    Text frames are left out: ``doc.findAll`` already searches them (labelled ``text box``) and
    drops hits inside pending deletions, while ``getString()`` here would return struck text as
    live and count every frame hit twice. As-character shapes and Word text boxes are skipped too.
    """
    try:
        draw_page = doc.getDrawPage()
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("search: draw-page sweep failed", exc_info=True)
        return
    for shape in iter_draw_shapes(draw_page):
        try:
            if shape_is_as_character(shape) or shape_is_text_box(shape) or supports_service(shape, "com.sun.star.text.TextFrame"):
                continue
            text = shape.getString() if hasattr(shape, "getString") else ""
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("iter_floating_shape_texts: shape text unreadable", exc_info=True)
            continue
        yield shape, text


def shape_display_name(shape: Any) -> str:
    return shape.Name.strip() or "(unnamed shape)"


def iter_shape_hits(doc: Any, pattern: str, use_regex: bool, case_sensitive: bool) -> Iterator[tuple[str, str, str]]:
    for shape, shape_text in iter_floating_shape_texts(doc):
        hits = shape_text_hits(shape_text, pattern, use_regex, case_sensitive)
        if not hits:
            continue
        sname = uno_read(lambda: shape_display_name(shape), "(unnamed shape)")
        for hit in hits:
            yield hit, "shape '%s'" % sname, shape_text.strip()


def iter_comment_hits(doc: Any, pattern: str, use_regex: bool, case_sensitive: bool) -> Iterator[tuple[str, str, str]]:
    if uno_read(lambda: doc.getTextFields().createEnumeration(), FAILED) is FAILED:
        return
    for field in iter_annotations(doc):
        try:
            content = field.Content
            author = field.Author.strip()
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("iter_comment_hits: annotation field unreadable", exc_info=True)
            continue
        for hit in shape_text_hits(content, pattern, use_regex, case_sensitive):
            yield hit, "comment by '%s'" % (author or "unknown"), content.strip()


def _search_descriptor(doc: Any, pattern: str, use_regex: bool, case_sensitive: bool) -> Any:
    sd = doc.createSearchDescriptor()
    sd.SearchString = pattern
    sd.SearchRegularExpression = use_regex
    sd.SearchCaseSensitive = case_sensitive
    return sd


def find_ranges_regex_case(
    doc: Any, pattern: str, use_regex: bool, case_sensitive: bool, all_matches: bool,
    keep: Callable[[Any], bool] | None = None,
) -> list[Any]:
    # Callers validate the pattern with validate_icu_regex before searching.
    sd = _search_descriptor(doc, pattern, use_regex, case_sensitive)
    deletions = TrackedDeletions(doc)
    hits = _iter_descriptor_hits(doc, sd, deletions, literal=False)
    if keep is not None:
        hits = filter(keep, hits)
    if not all_matches:
        hit = next(hits, None)
        return [] if hit is None else [hit]
    return list(islice(hits, MAX_SEARCH_REPLACEMENTS))


def old_content_covers_most(doc: Any, needle_len: int) -> bool:
    """Check whether a search needle spans more than half the document body.

    Compares *needle_len* against the visible body length (``get_document_length``).
    If the needle length exceeds half the body character count, caller directs the user
    to target='full_document'. Short needles (under 100 characters) are never oversized:
    local edits on small documents or headings must not be forced to whole-document
    replacements. An empty body or non-positive needle length returns False.
    """
    if needle_len < MIN_OVERSIZED_CHARS:
        return False
    length = get_document_length(doc)
    return 0 < length < 2 * needle_len


def _fold_for_miss_compare(s: str, *, lenient: bool) -> tuple[str, list[int]]:
    if not lenient:
        return s, list(range(len(s)))
    folded_s, spans = _fold_with_spans(s, case_sensitive=False, folded=True)
    return folded_s, [span[0] for span in spans]


def _visible_text_contains_needle(hay: str, needle: str, *, lenient: bool) -> bool:
    """True when *needle* appears in the document's visible haystack even though LO search missed it."""
    if not needle or not hay:
        return False
    folded_needle, _needle_map = _fold_for_miss_compare(normalize_linebreaks(needle), lenient=lenient)
    folded_hay, _hay_map = _fold_for_miss_compare(normalize_linebreaks(hay), lenient=lenient)
    return bool(folded_needle) and folded_needle in folded_hay


def closest_mismatch(
    needle: str,
    hay: str,
    *,
    lenient: bool,
) -> dict[str, Any] | None:
    """Find the best-matching window in *hay* for *needle* and report its first mismatch.

    Windows are scored by folded common-prefix length, with ties broken by earlier
    start. If the folded needle appears as a prefix of any window (an exact match),
    None is returned. Candidate starts are accelerated via str.find on the prefix.
    """
    if not needle or not hay:
        return None

    folded_needle, needle_map = _fold_for_miss_compare(needle, lenient=lenient)
    folded_hay, hay_map = _fold_for_miss_compare(hay, lenient=lenient)

    needle_len = len(folded_needle)
    hay_len = len(folded_hay)
    if needle_len == 0 or hay_len == 0:
        return None

    min_score = max(1, min(8, needle_len // 2))
    candidate = folded_needle[:min_score]

    best_score = -1
    best_i = -1
    best_diff = -1
    comparisons = 0
    max_comparisons = 2_000_000

    start_pos = 0
    while True:
        if comparisons >= max_comparisons:
            break
        i = folded_hay.find(candidate, start_pos)
        if i == -1:
            break
        start_pos = i + 1

        window_len = min(needle_len, hay_len - i)
        mismatch_found = False
        diff_idx = -1
        score = min_score
        comparisons += min_score
        for j in range(min_score, window_len):
            comparisons += 1
            if folded_needle[j] == folded_hay[i + j]:
                score += 1
            else:
                mismatch_found = True
                diff_idx = j
                break
            if comparisons >= max_comparisons:
                break

        if not mismatch_found and score == needle_len:
            return None

        if mismatch_found and score > best_score:
            best_score = score
            best_i = i
            best_diff = diff_idx

    if best_score < min_score:
        return None

    diff_at = needle_map[best_diff]
    raw_needle_char = needle[diff_at]
    raw_hay_pos = hay_map[best_i + best_diff]
    raw_hay_char = hay[raw_hay_pos]

    raw_start = hay_map[best_i]
    raw_end = hay_map[min(best_i + needle_len - 1, hay_len - 1)] + 1
    window = hay[raw_start:raw_end]
    preview = window[:16] + ("\u2026" if len(window) > 16 else "")

    msg = (
        f"closest match starts {preview!r}, differs at character {diff_at}: "
        f"{raw_needle_char} vs {raw_hay_char}"
    )
    return {
        "closest_match": preview,
        "diff_at": diff_at,
        "message": msg,
    }


MAX_MISS_HAYSTACK_CHARS = 2_000_000


def get_search_miss_haystack(doc: Any) -> str:
    """Read all searchable Writer XText regions (without tracked deletions) for near-miss search.

    Regions are deduplicated by UNO identity in ``_iter_searchable_xtexts`` rather than text,
    so separate page-style headers or footers with identical copy may repeat within the cap.
    """
    try:
        deletions = TrackedDeletions(doc)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning("Failed to read redlines for search miss: %s", exc)
        return ""

    parts: list[str] = []
    for xtext in _iter_searchable_xtexts(doc):
        try:
            region_text = get_string_without_tracked_deletions(xtext, deletions.state_at(xtext))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.warning("Failed to read text region for search miss: %s", exc)
            continue
        if region_text:
            parts.append(region_text)

    hay = "\n".join(parts)
    return hay[:MAX_MISS_HAYSTACK_CHARS]


def search_closest_mismatch(
    doc: Any,
    needle: str,
    *,
    lenient: bool = True,
    hay: str | None = None,
) -> dict[str, Any] | None:
    """Find the closest matching passage in the document for a failed search needle."""
    if hay is None:
        hay = get_search_miss_haystack(doc)
    return closest_mismatch(needle, hay, lenient=lenient)


def drawing_shape_object_containing(
    doc: Any,
    search_string: str,
    *,
    use_regex: bool = False,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
) -> Any | None:
    pattern = search_string.strip()
    if not pattern:
        return None
    for shape, text in iter_floating_shape_texts(doc):
        if shape_text_hits(text, pattern, use_regex, case_sensitive):
            return shape
    return None


def drawing_shape_containing(
    doc: Any,
    search_string: str,
    *,
    use_regex: bool = False,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
) -> str | None:
    shape = drawing_shape_object_containing(
        doc, search_string, use_regex=use_regex, case_sensitive=case_sensitive)
    if shape is None:
        return None
    return shape_display_name(shape)


def _preview_matches(hits: Iterator[tuple[str, str, str]], limit: int) -> list[dict[str, Any]]:
    return [{"text": hit, "location": location, "context": context} for hit, location, context in islice(hits, limit)]


def sweep_draw_shape_preview_matches(doc: Any, pattern: str, use_regex: bool, case_sensitive: bool, limit: int = DEFAULT_SEARCH_RESULTS) -> list[dict[str, Any]]:
    """Edit-reachable draw-layer hits for dry_run (same skip rules as search sweep)."""
    return _preview_matches(iter_shape_hits(doc, pattern, use_regex, case_sensitive), limit)


def sweep_comment_preview_matches(doc: Any, pattern: str, use_regex: bool, case_sensitive: bool, limit: int = DEFAULT_SEARCH_RESULTS) -> list[dict[str, Any]]:
    return _preview_matches(iter_comment_hits(doc, pattern, use_regex, case_sensitive), limit)


class SearchInDocument(ToolBase):
    """Search for text anywhere in a document (body, tables, text boxes) and report where."""

    name: str | None = "search"
    # The bare name "search" has no read-verb prefix or later token, so the name heuristic would class it as mutating.
    is_mutation: bool | None = False
    description: str = (
        "Search for text ANYWHERE in the document using LibreOffice native search — body paragraphs "
        "and headings, table cells, text boxes / frames, floating drawing shapes, page headers/footers, "
        "AND comments (annotations) are all covered. Each match reports WHERE it was found (location, "
        "e.g. \"body\", \"table 'Table1' cell B2\", \"text box 'Frame1'\", \"shape 'Shape 1'\", "
        "\"header (page style 'Standard')\", \"comment by 'Ana'\") plus the surrounding paragraph (or "
        "shape/comment text) for context. "
        "With regex=true, body/table/frame hits use LibreOffice/ICU regex; patterns use ICU syntax "
        "(validated by LibreOffice before searching; e.g. (?<name>...) not (?P<name>...)); shape and "
        "comment sweeps use Python re, so ICU-only syntax such as \\p{Lu} finds nothing there."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Search string or regex pattern."},
            "regex": {"type": "boolean", "default": False, "description": "Use regular expression (ICU syntax)."},
            "case_sensitive": case_sensitive_param(),
            "max_results": {
                "type": "integer",
                "default": DEFAULT_SEARCH_RESULTS,
                "description": "Maximum results to return. Must be a positive integer.",
            },
            "return_offsets": {"type": "boolean", "default": False, "description": (
                "If true, returns {start, end, text} offsets in get_content's document_length "
                "space, for body paragraphs only (no tables, regex, shapes or comments).")},
        },
        "required": ["pattern"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    tier: str = "core"

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        max_results = kwargs["max_results"]
        if max_results < 1:
            return self._tool_error("max_results must be a positive integer.", code="INVALID_PARAM")

        pattern = kwargs["pattern"]
        if not pattern:
            return self._tool_error("pattern is required.", code="INVALID_PARAM")

        use_regex = kwargs["regex"]
        case_sensitive = resolve_case_sensitive(kwargs.get("case_sensitive"))
        return_offsets = kwargs["return_offsets"]

        if return_offsets and use_regex:
            return self._tool_error(
                "return_offsets does not support regex=true; use regex=false or omit return_offsets.",
                code="INVALID_PARAM")
        if return_offsets:
            ranges = find_text_ranges(
                ctx.doc, pattern, limit=max_results, case_sensitive=case_sensitive)
            offsets_result: dict[str, Any] = {
                "status": "ok",
                "ranges": ranges,
                "matched_case_sensitive": case_sensitive,
            }
            if not ranges and document_has_tracked_deletions(ctx.doc):
                offsets_result["note"] = _TRACKED_DELETION_HINT.strip()
            return offsets_result

        if use_regex:
            rex_err = validate_icu_regex(ctx.ctx, pattern)
            if rex_err:
                return self._tool_error(invalid_regex_tool_message(rex_err), code="INVALID_REGEX", count=0)

        doc = ctx.doc
        labeler = LocationLabeler(doc)
        deletions = TrackedDeletions(doc)
        try:
            sd = _search_descriptor(doc, pattern, use_regex, case_sensitive)
            hits = _iter_descriptor_hits_with_text(doc, sd, deletions, literal=not use_regex, with_text=True)
            found, pre_shown = next(hits, (None, None))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.exception("search: createSearchDescriptor / findFirst failed")
            return self._tool_error(
                "search failed: %s" % exc,
                code="SEARCH_FAILED",
                top_level={"matched_case_sensitive": case_sensitive},
            )

        matches: list[dict[str, str]] = []

        def add(text: str, location: str, context: str) -> None:
            matches.append({"text": text, "location": location, "context": context})

        total_count = 0
        warning = None
        while found is not None and total_count < MAX_SEARCH_HITS:
            try:
                hit_text = found.getString()
                shown = hit_text if pre_shown is None else pre_shown
            except Exception as exc:
                reraise_if_disposed(exc)
                log.exception("search: hit read failed")
                warning = "Text-model search ended early after a hit read failure; count may be incomplete."
                break
            if hit_text == "":
                # Zero-width matches do not advance findNext, so stop the walk and flag truncation.
                warning = "Search stopped on a zero-width match; count may be incomplete."
                break
            total_count += 1
            if len(matches) < max_results:
                add(
                    shown,
                    labeler.describe(found),
                    enclosing_paragraph_text(found, deletions),
                )
            try:
                found, pre_shown = next(hits, (None, None))
            except Exception as exc:
                reraise_if_disposed(exc)
                log.exception("search: findNext failed")
                warning = "Text-model search ended early after a findNext failure; count may be incomplete."
                break

        shape_comment_warning = shape_sweep_skip_reason(pattern, use_regex)
        if shape_comment_warning is None:
            for extra in (
                iter_shape_hits(doc, pattern, use_regex, case_sensitive),
                iter_comment_hits(doc, pattern, use_regex, case_sensitive),
            ):
                for hit, location, context in extra:
                    if total_count >= MAX_SEARCH_HITS:
                        break
                    total_count += 1
                    if len(matches) < max_results:
                        add(hit, location, context)
                if total_count >= MAX_SEARCH_HITS:
                    break

        if warning is None and total_count >= MAX_SEARCH_HITS:
            warning = "Search stopped after %d matches; count may be incomplete." % MAX_SEARCH_HITS

        result = {
            "status": "ok",
            "matches": matches,
            "count": total_count,
            "returned": len(matches),
            "matched_case_sensitive": case_sensitive,
        }
        if total_count == 0 and document_has_tracked_deletions(doc):
            result["note"] = _TRACKED_DELETION_HINT.strip()

        if warning is not None:
            result["truncated"] = True
            result["warning"] = warning
        elif shape_comment_warning is not None:
            result["warning"] = shape_comment_warning

        returned = len(matches)
        if returned < total_count and warning is None:
            result["hint"] = search_results_cap_hint(returned, total_count)

        return result


class AdvancedSearch(ToolBaseDummy):
    name: str | None = "advanced_search"
    description: str = "Full-text search with Snowball stemming. Supports boolean queries: AND (default), OR, NOT, NEAR/N. Language auto-detected from document locale. Returns matching paragraphs with context and nearest heading bookmark. Use around_page to restrict results near a specific page."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": ("Search query. Examples: 'climate change', 'energy AND renewable', 'solar OR wind', 'climate NOT politics', 'ocean NEAR/3 warming'")},
            "max_results": {"type": "integer", "description": "Maximum results to return (default: 20)"},
            "context_paragraphs": {"type": "integer", "description": "Paragraphs of context around each match (default: 1)"},
            "around_page": {"type": "integer", "description": ("Restrict results to paragraphs near this 0-based page index (the user's page 2 is page=1; optional). Enables page numbers in results.")},
            "page_radius": {"type": "integer", "description": ("Page radius for around_page filter (default: 1, meaning +/-1 page)")},
            "include_pages": {"type": "boolean", "description": ("Add 0-based page numbers (the user's page 2 is page=1) to results. Automatic when around_page is set. (default: false)")},
        },
        "required": ["query"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return self._tool_error("query is required.", code="INVALID_PARAM")

        idx_svc = ctx.services.writer_index
        around_page = kwargs.get("around_page")
        page_radius = kwargs.get("page_radius", 1)
        include_pages = kwargs.get("include_pages", False)

        if around_page is not None:
            include_pages = True

        try:
            result = idx_svc.search_boolean(ctx.doc, query, max_results=kwargs.get("max_results", 20), context_paragraphs=kwargs.get("context_paragraphs", 1))
        except ValueError as e:
            return self._tool_error(str(e), code="INVALID_PARAM")

        if include_pages and result.get("matches"):
            page_map = _build_page_map(ctx.doc)
            for m in result["matches"]:
                pi = m.get("paragraph_index")
                if pi is not None and pi in page_map:
                    m["page"] = page_map[pi]

            if around_page is not None:
                lo = around_page - page_radius
                hi = around_page + page_radius
                before_count = len(result["matches"])
                # Matches without a mapped page cannot be placed near any page.
                result["matches"] = [m for m in result["matches"] if m.get("page") is not None and lo <= m["page"] <= hi]
                result["returned"] = len(result["matches"])
                result["filtered_by_page"] = {"around_page": around_page, "page_radius": page_radius, "before_filter": before_count}

        return {"status": "ok", **result}


def _build_page_map(doc: Any) -> dict[int, int]:
    """Build a mapping of paragraph_index to 0-based page index.

    The map is rebuilt on every call: a document changes between calls. Uses
    with_view_cursor_left_body_locked to ensure controllers are unlocked before
    restoring the view cursor.
    """
    try:
        controller = doc.getCurrentController()
        vc = controller.getViewCursor()
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("advanced_search: could not read the view cursor")
        return {}

    def _walk() -> dict[int, int]:
        page_map: dict[int, int] = {}
        try:
            text = doc.getText()
            enum = text.createEnumeration()
            idx = 0
            for para in iter_elements(enum):
                try:
                    vc.gotoRange(para.getStart(), False)
                    lo_page = vc.getPage()
                    # 0 = unset/not laid out; LibreOffice pages are 1-based.
                    if lo_page > 0:
                        page_map[idx] = lo_page - 1
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("advanced_search: page lookup failed for paragraph %s", idx, exc_info=True)
                idx += 1
        except Exception as exc:
            reraise_if_disposed(exc)
            log.exception("advanced_search: page map walk failed")
        return page_map

    return with_view_cursor_left_body_locked(doc, vc, _walk)


class GetIndexStats(ToolBaseDummy):
    name: str | None = "get_index_stats"
    description: str = "Get search index statistics: paragraph count, unique stems, language, build time, and top 20 most frequent stems."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        idx_svc = ctx.services.writer_index
        result = idx_svc.get_index_stats(ctx.doc)
        return {"status": "ok", **result}
