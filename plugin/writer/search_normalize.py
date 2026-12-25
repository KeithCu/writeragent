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
"""Text-only matching rules for literal search: space, quote and dash folding; MatchMode passes; old_content normalization; LibreOffice regex escaping; lenient replacement projection."""

from __future__ import annotations

import difflib
import re as re_mod
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from plugin.doc.text_helpers import normalize_linebreaks
from plugin.writer import html_import, xhtml_style_postprocess as xhtml_post
from plugin.writer.search_options import case_ladder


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

QUOTE_FOLD_MAP = {
    **{cp: "'" for cp in _SINGLE_QUOTE_CODEPOINTS if cp != 0x0027},
    **{cp: '"' for cp in _DOUBLE_QUOTE_CODEPOINTS if cp != 0x0022},
}
_PUNCT_FOLD_MAP = {
    **QUOTE_FOLD_MAP,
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
    skipped_index_matches: int = field(default=0, compare=False)

    def result_fields(self) -> dict[str, bool]:
        return {
            "matched_case_sensitive": self.case_sensitive,
            "matched_folded": self.folded,
        }

    def apply_result_fields(self, res: dict[str, Any]) -> None:
        """Write match-mode fields into *res* and note skipped index matches on success."""
        res.update(self.result_fields())
        skipped = self.skipped_index_matches
        if skipped and res.get("status") == "ok":
            noun = "match" if skipped == 1 else "matches"
            note = f"Skipped {skipped} {noun} in a table of contents / index."
            if "message" in res:
                res["message"] = f"{res['message'].rstrip()} {note}"
            else:
                res["note"] = note
            res["skipped_index_matches"] = skipped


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


def _fold_cluster(cluster: str, *, case_sensitive: bool, folded: bool) -> str:
    """Canonicalize one non-space text cluster using the shared search-folding rules.

    Final sigma is the only context-dependent mapping in ``str.lower``, so folding
    ``ς`` to ``σ`` keeps per-cluster folding equal to whole-string lowering.
    """
    norm = unicodedata.normalize("NFC", cluster).replace(_SOFT_HYPHEN, "")
    norm = norm.translate(_FOLD_NORMALIZE_MAP if folded else SPACE_NORMALIZE_MAP)
    return norm if case_sensitive else norm.lower().replace("ς", "σ")


def fold_with_spans(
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
    plain = html_import.plain_text_if_markup(text)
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
        return normalize_linebreaks(html_import.plain_text_if_markup(text))
    return normalize_linebreaks(text).strip("\n")


def is_word_char(ch: str) -> bool:
    """True when *ch* continues a word (letter, digit, soft hyphen, or Unicode category M mark).

    Combining marks (Unicode category M: accents, vowel signs, diacritics) belong to the preceding
    base character's grapheme cluster, so a word token, range bookmark, or hyperlink must not split
    before them.
    """
    return ch.isalnum() or ch == _SOFT_HYPHEN or unicodedata.category(ch).startswith("M")


def _tokenize_for_projection(text: str) -> list[str]:
    """Split *text* into lossless tokens: word runs, horizontal-space runs, linebreaks, or single chars.

    A linebreak token also takes the horizontal-space runs directly before and after it, so a
    line break with or without spaces beside it is still one token between two words.
    """
    tokens: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in _HORIZONTAL_SPACE_CHARS or ch in "\r\n":
            j = i
            while j < n and text[j] in _HORIZONTAL_SPACE_CHARS:
                j += 1
            if j < n and text[j] in "\r\n":
                j += 2 if text[j : j + 2] == "\r\n" else 1
                while j < n and text[j] in _HORIZONTAL_SPACE_CHARS:
                    j += 1
            tokens.append(text[i:j])
            i = j
        elif is_word_char(ch):
            j = i + 1
            while j < n and is_word_char(text[j]):
                j += 1
            tokens.append(text[i:j])
            i = j
        else:
            tokens.append(ch)
            i += 1
    return tokens


def _canonical_token(tok: str) -> str:
    """Fold *tok* under the shared search-folding rules."""
    if "\n" in tok or "\r" in tok or is_horizontal_space(tok):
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
      every folded difference across the match. Spaces beside a line break keep their
      document form too.
    """
    if not old_text:
        return new_text
    doc_tokens = _tokenize_for_projection(doc_text)
    old_tokens = _tokenize_for_projection(old_text)
    if not _tokens_align(doc_tokens, old_tokens):
        return new_text

    old_lead = is_horizontal_space(old_tokens[0])
    old_trail = is_horizontal_space(old_tokens[-1])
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
    if old_lead and not is_horizontal_space(new_tokens[0]):
        new_tokens = [old_tokens[0], *new_tokens]
    if old_trail and not is_horizontal_space(new_tokens[-1]):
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
    A line break in the needle matches the paragraph's manual line break with or without
    horizontal spaces beside it, but a space never stands in for the break itself.
    """
    s = s.translate(SPACE_NORMALIZE_MAP)
    escaped = _REGEX_META_RE.sub(r'\\\1', s)
    if allow_nfd:
        escaped = _expand_nfd_alternations(escaped)
    if fold:
        escaped = _SINGLE_QUOTE_RE.sub(lambda match: SINGLE_QUOTE_CLASS, escaped)
        escaped = _DOUBLE_QUOTE_RE.sub(lambda match: DOUBLE_QUOTE_CLASS, escaped)
        escaped = _DASH_RE.sub(lambda match: DASH_CLASS, escaped)
    # A manual line break is character 10 in the paragraph text (sw/source/core/unocore/unotext.cxx
    # SwXText::insertControlCharacter). A read keeps the spaces beside <br/>, but html_to_search_text
    # drops them, so spaces next to a break are optional. A run of consecutive breaks becomes one
    # optional-space class per gap, so no two quantifiers compete for the same spaces (adjacent
    # quantifiers would backtrack exponentially on a near miss). The class has no literal spaces,
    # so the space expansion below leaves the inserted pattern alone.
    escaped = re_mod.sub(
        r"(?: *\n)+ *",
        lambda match: HORIZONTAL_SPACE_CLASS
        + "*"
        + ("\n" + HORIZONTAL_SPACE_CLASS + "*") * match.group().count("\n"),
        escaped,
    )
    return re_mod.sub(r' +', lambda match: HORIZONTAL_SPACE_CLASS + '+', escaped)
