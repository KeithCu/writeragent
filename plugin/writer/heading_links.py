# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Heading snapshot and outline-link retargeting after Writer edits, and bare heading-link resolution before HTML writes."""

from __future__ import annotations

import html as html_mod
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from plugin.doc.text_helpers import (
    TrackedDeletions,
    get_string_without_tracked_deletions,
    iter_elements,
    iter_xtext_paragraphs,
)
from plugin.framework.errors import Diagnostic, similar_names, uno_read
from plugin.writer import shape_text_search, xhtml_style_postprocess as xhtml_post
from plugin.writer.html_import_styles import written_heading_texts
from plugin.writer.hyperlink_fixup import StaleReason, heading_renames, retarget_outline_links

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from plugin.writer.edit_review import EditReviewSession


def document_headings(doc: Any) -> list[tuple[int, str]]:
    """Collect ``(level, text)`` headings from the body, table cells, and text frames (Word text boxes included).

    ``SwNodes::UpdateOutlineNode`` (sw/source/core/docnode/ndnum.cxx) adds any text node
    with ``OutlineLevel > 0`` to the outline list, and ``SwDoc::GotoOutline``
    (sw/source/core/doc/docnum.cxx) searches that list. The body-only ``build_heading_tree``
    misses headings inside tables and text frames. When the document has tracked deletions, every
    paragraph is walked so a deletion's end marker in a non-heading paragraph updates state.
    """
    texts: list[Any] = []
    body_text = uno_read(lambda: doc.getText(), None)
    if body_text is not None:
        texts.append(body_text)
    frames = uno_read(lambda: doc.getTextFrames(), None)
    if frames is not None:
        frame_names: tuple[Any, ...] = uno_read(lambda: tuple(shape_text_search.iter_text_frame_names(doc)), ())
        for name in frame_names:
            frame_text = uno_read(lambda: frames.getByName(name).getText(), None)
            if frame_text is not None:
                texts.append(frame_text)

    deletions = TrackedDeletions(doc)
    headings: list[tuple[int, str]] = []
    for text_obj in texts:
        for para, state in iter_xtext_paragraphs(text_obj, deletions.state_at(text_obj)):
            level = uno_read(lambda: para.getPropertyValue("OutlineLevel"), 0)
            is_heading = level > 0
            if not is_heading and not deletions:
                continue
            text = uno_read(
                lambda: get_string_without_tracked_deletions(para, state),
                "",
            )
            if is_heading and text:
                headings.append((level, text))
    return headings


def _touches_heading(text_range: Any) -> bool:
    """True when any paragraph intersecting *text_range* has ``OutlineLevel > 0``."""
    enum = uno_read(
        lambda: text_range.getText().createTextCursorByRange(text_range).createEnumeration(),
        None,
    )
    if enum is None:
        return False
    for para in iter_elements(enum):
        level = uno_read(lambda: para.getPropertyValue("OutlineLevel"), 0)
        if level > 0:
            return True
    return False


def headings_if_touched(doc: Any, ranges: list[Any]) -> list[tuple[int, str]] | None:
    """Snapshot document headings only when at least one edited range touches a heading."""
    if any(_touches_heading(r) for r in ranges):
        return document_headings(doc)
    return None


def retarget_renamed_links(
    session: EditReviewSession,
    doc: Any,
    before: list[tuple[int, str]] | None,
    edits: int = 1,
) -> tuple[int, dict[str, StaleReason]]:
    """Retarget outline links when *before* headings were renamed or removed, returning ``(count, stale)`` where *stale* maps URL to reason.

    *edits* is the number of places the edit replaced.
    """
    if not before:
        return 0, {}
    after = document_headings(doc)
    renames, lost = heading_renames(before, after, edits)
    if not renames and not lost:
        return 0, {}
    successors: dict[str, str | None] = {text: text for _level, text in after}
    successors.update(renames)
    successors.update(dict.fromkeys(lost))
    return session.tag_side_effects(lambda: retarget_outline_links(doc, successors))


LINK_TARGET_NOT_FOUND = "LINK_TARGET_NOT_FOUND"
_HREF_FRAGMENT_RE = re.compile(r'(<a\b[^>]*?\bhref=)(["\'])#([^"\']*)\2', re.IGNORECASE)
_ID_NAME_RE = re.compile(r'(?<![-\w])(?:id|name)=(["\'])(.*?)\1', re.IGNORECASE)


def has_bare_fragment_links(content: str) -> bool:
    """Return True if content contains an anchor tag with a bare fragment href."""
    if not content or "#" not in content or "href" not in content.lower():
        return False
    for m in _HREF_FRAGMENT_RE.finditer(content):
        frag = m.group(3)
        if frag and "|" not in frag:
            return True
    return False


def _compile_heading_id_pattern(heading: str) -> re.Pattern[str]:
    # Exported heading anchors use "a_<label>_<title>" where <label> folds non-ASCII-alnum
    # characters to "_": empty ("a__Title"), alphanumeric-starting ("a_A__Title",
    # "a_Article_II__Title"), or punctuation-wrapped ("a__a__Title" for "(a)",
    # "a___1__Title" for "§ 1."). A leading "_" requires a closing "_" before the separator
    # so an unnumbered heading like "a__2024_Review" does not match "Review".
    return re.compile(
        r"a_(?:[A-Za-z0-9]+(?:_+[A-Za-z0-9]+)*_*|_+[A-Za-z0-9]+(?:_+[A-Za-z0-9]+)*_+)?_"
        + xhtml_post.heading_id_pattern(heading)
    )


_LINK_TARGET_ADVICE = (
    'Use the exact heading text, href="#Heading text|outline", or give the target element '
    "an id and link to that."
)
_MAX_CLOSEST_HEADING_SUGGESTIONS = 10


def resolve_heading_links(
    content: str,
    document_headings: Iterable[str],
    *,
    is_bookmark: Callable[[str], bool],
) -> tuple[str, list[Diagnostic]]:
    """Rewrite bare href="#Heading" anchors to href="#Heading|outline" when the fragment
    matches a heading (exact, unique case-insensitive, or unique export anchor id ``a__…``);
    return the rewritten HTML and one LINK_TARGET_NOT_FOUND warning per distinct fragment
    that matches no heading, no id/name in *content*, and no existing bookmark, or matches
    several headings.
    """
    if not has_bare_fragment_links(content):
        return content, []

    # Targets matching an element id or anchor name within written HTML are preserved so
    # bookmark-based jumps succeed natively (sw/source/filter/html/htmlgrin.cxx:1370 InsertBookmark).
    id_names: set[str] = {
        " ".join(unquote(html_mod.unescape(m.group(2))).split())
        for m in _ID_NAME_RE.finditer(content)
    }

    # Collect normalized heading texts from written content and document headings.
    heading_set: set[str] = {
        " ".join(h.split())
        for h in written_heading_texts(content)
    }
    heading_set.update(
        " ".join(h.split())
        for h in document_headings
    )
    heading_set.discard("")

    diagnostics: list[Diagnostic] = []
    seen_missing: set[str] = set()
    closest_lookups = 0
    match_cache: dict[str, tuple[str | None, list[str]]] = {}
    sorted_headings: list[str] | None = None
    heading_patterns: list[tuple[str, re.Pattern[str]]] | None = None

    def _get_sorted_headings() -> list[str]:
        nonlocal sorted_headings
        if sorted_headings is None:
            sorted_headings = sorted(heading_set)
        return sorted_headings

    def _match_heading(name: str) -> tuple[str | None, list[str]]:
        """Resolve *name* in three tiers: exact, unique case-insensitive, and unique a__ id.

        Writer's own ``SwDoc::GotoOutline`` requires the exact heading text, so the
        rewrite uses the matched heading's real text. Results are cached per distinct
        *name* and each heading's export-anchor regex is compiled at most once per call
        so large documents with many links do not thrash Python's regex cache.
        """
        nonlocal heading_patterns
        cached = match_cache.get(name)
        if cached is not None:
            return cached

        if name in heading_set:
            result: tuple[str | None, list[str]] = (name, [])
            match_cache[name] = result
            return result

        folded = name.casefold()
        case_matches = sorted(h for h in heading_set if h.casefold() == folded)
        if case_matches:
            result = (case_matches[0], []) if len(case_matches) == 1 else (None, case_matches)
            match_cache[name] = result
            return result

        if name.startswith("a_"):
            if heading_patterns is None:
                heading_patterns = [
                    (h, _compile_heading_id_pattern(h))
                    for h in _get_sorted_headings()
                ]
            id_matches = [h for h, pat in heading_patterns if pat.fullmatch(name) is not None]
            if id_matches:
                # heading_id_pattern matches one id character per heading character, so the
                # longest heading is the reading with the shortest inferred label; this keeps
                # ids from swallowing leading title words into the label.
                longest = max(len(h) for h in id_matches)
                id_matches = [h for h in id_matches if len(h) == longest]
                result = (id_matches[0], []) if len(id_matches) == 1 else (None, id_matches)
                match_cache[name] = result
                return result

        result = (None, [])
        match_cache[name] = result
        return result

    # Writer resolves hyperlinks in SwView::JumpToSwMark (sw/source/uibase/uiview/view2.cxx).
    # Without a '|suffix', it only checks bookmarks and anchor names; bare '#Heading' links fail
    # to navigate. Adding '|outline' directs navigation to SwDoc::GotoOutline
    # (sw/source/core/doc/docnum.cxx), matching headings by outline text.
    def _replace_link(m: re.Match[str]) -> str:
        nonlocal closest_lookups
        prefix = m.group(1)
        quote = m.group(2)
        frag = m.group(3)

        if not frag or "|" in frag:
            return m.group(0)

        name = " ".join(unquote(html_mod.unescape(frag)).split())
        if not name or name in id_names or is_bookmark(name):
            return m.group(0)

        target, ambiguous = _match_heading(name)
        if target is not None:
            escaped = html_mod.escape(target, quote=True)
            return f"{prefix}{quote}#{escaped}|outline{quote}"

        if name not in seen_missing:
            seen_missing.add(name)
            if ambiguous:
                candidates = ", ".join(f'"{h}"' for h in ambiguous)
                msg = (
                    f'Link target "#{name}" matches several headings: {candidates}. '
                    f"{_LINK_TARGET_ADVICE}"
                )
            else:
                closest: list[str] = []
                if closest_lookups < _MAX_CLOSEST_HEADING_SUGGESTIONS:
                    closest_lookups += 1
                    closest = similar_names(name, _get_sorted_headings())
                closest_suffix = (
                    " Closest headings: " + ", ".join(f'"{h}"' for h in closest) + "."
                    if closest
                    else ""
                )
                msg = (
                    f'Link target "#{name}" matches no heading or bookmark and will not jump anywhere. '
                    f"{_LINK_TARGET_ADVICE}{closest_suffix}"
                )
            diagnostics.append({
                "code": LINK_TARGET_NOT_FOUND,
                "link_target": f"#{name}",
                "message": msg,
            })
        return m.group(0)

    rewritten = _HREF_FRAGMENT_RE.sub(_replace_link, content)
    return rewritten, diagnostics
