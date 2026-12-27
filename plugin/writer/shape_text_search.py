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
"""Text outside the body text model: floating draw shapes, Word text boxes and comments. It enumerates them, finds and replaces in shape text (Python re with the timeout worker), and builds the dry-run preview sweeps."""

from __future__ import annotations

import logging
import re as re_mod
from itertools import chain, islice
from typing import Any, Iterator

from plugin.doc.text_helpers import FAILED, iter_annotations
from plugin.draw.tree import is_group, iter_children, iter_shape_addresses, shape_is_as_character
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service
from plugin.framework.worker_pool import run_in_background
from plugin.writer import nbsp_normalize
from plugin.writer.search_normalize import QUOTE_FOLD_MAP
from plugin.writer.search_options import (
    DEFAULT_SEARCH_RESULTS,
    SEARCH_CASE_SENSITIVE_DEFAULT,
    validate_regex_pattern,
)

log = logging.getLogger("writeragent.writer")


_SHAPE_REGEX_TIMEOUT_SEC = 0.25
_shape_regex_inflight: Any = None


# Literal shape and comment search folds typographic quotes; dashes and spaces
# stay literal here.
_SHAPE_QUOTE_FOLD = str.maketrans(QUOTE_FOLD_MAP)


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


def iter_draw_shapes(container: Any) -> Iterator[Any]:
    for _i, shape in iter_children(container):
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
    for i, shape in iter_children(page):
        for address, box_shape, frame in shape_text_boxes(i, shape):
            boxes.append((address, box_shape, frame.getName()))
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


def replace_text_in_shape(
    shape: Any,
    old: str,
    new: str,
    *,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
    use_regex: bool = False,
    all_matches: bool = False,
    occurrence: int = 0,
) -> int:
    """Replace one match (0-based *occurrence*) or every match (with *all_matches*) of *old* with
    *new* inside a drawing shape's own text, preserving surrounding formatting via a text cursor.
    Returns the number of replacements made (0 on miss, out-of-range *occurrence*, or ordinary UNO
    failure; disposal propagates).

    Iterates matches from last to first so earlier offsets stay valid when *new* differs in
    length from the match. Character-offset navigation (goRight) counts a text field as one
    unit while getString() expands its text; a prefix probe checks both ends of every match
    and refuses before writing if a field shifts any of them."""
    try:
        xtext = shape.getText()
        s = xtext.getString()
    except Exception as exc:
        reraise_if_disposed(exc, object_type="Text")
        return 0
    spans = list(
        iter_shape_text_spans(s, old, case_sensitive=case_sensitive, use_regex=use_regex)
    )
    if not spans:
        return 0
    if not all_matches:
        if occurrence < 0 or occurrence >= len(spans):
            return 0
        spans = spans[occurrence : occurrence + 1]
    try:
        # goRight counts a text field as one cursor unit, but getString() expands it to its text, so
        # a field can shift later offsets. Check both ends of every match before writing anything,
        # because an empty field and a two-character field cancel out by the last match. On a
        # mismatch the caller returns SHAPE_TEXT_NEEDS_DELEGATION.
        for pos in chain.from_iterable(spans):
            prefix = s[:pos]
            probe = xtext.createTextCursorByRange(xtext.getStart())
            probe.goRight(len(prefix.encode("utf-16-le")) // 2, True)
            if probe.getString() != prefix:
                return 0
        for start, end in reversed(spans):
            # goRight counts UTF-16 code units, while str offsets count code points. Convert so astral
            # characters (emoji, rare CJK) in the shape text don't misalign the selection / corrupt text.
            left_units = len(s[:start].encode("utf-16-le")) // 2
            old_units = len(s[start:end].encode("utf-16-le")) // 2
            cursor = xtext.createTextCursorByRange(xtext.getStart())
            if left_units:
                cursor.goRight(left_units, False)
            cursor.goRight(old_units, True)
            replacement = new
            if "\xa0" in replacement:
                prev_char = "" if start == 0 or s[start - 1] == "\n" else s[start - 1]
                replacement = nbsp_normalize.normalize_replaced_nbsp(s[start:end], replacement, prev_char=prev_char)
            cursor.setString(replacement)
        return len(spans)
    except Exception as exc:
        reraise_if_disposed(exc, object_type="Text")
        return 0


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


def matching_draw_shapes(
    doc: Any,
    search_string: str,
    *,
    use_regex: bool = False,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
) -> list[tuple[Any, int]]:
    """Return ``(shape, match_count)`` for every floating draw shape matching *search_string*."""
    pattern = search_string.strip()
    if not pattern:
        return []
    out: list[tuple[Any, int]] = []
    for shape, text in iter_floating_shape_texts(doc):
        count = len(shape_text_hits(text, pattern, use_regex, case_sensitive))
        if count:
            out.append((shape, count))
    return out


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
