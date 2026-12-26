# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""U+00A0 artifacts that StarWriter's XHTML round trip leaves for ordinary spaces: the offset rule, plain-text normalization for inserts and replaces, and the post-import paragraph pass."""

from __future__ import annotations

import difflib
import itertools
import logging
import re
from typing import Any

from plugin.doc.text_helpers import ElementAnchor, TrackedDeletions, iter_elements
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service
from . import field_restore

log = logging.getLogger("writeragent.writer")


_SPACE_RUN_RE = re.compile(r"[ \xa0]+")


def nbsp_space_offsets(text: str, *, prev_char: str = "") -> list[int]:
    """Return offsets of U+00A0 in *text* that represent ordinary spaces after StarWriter import.

    ``XMLTextParagraphExport::exportCharacterData`` (``xmloff/source/text/txtparae.cxx:3757``)
    writes the first space of a mid-paragraph run literally as ``' '`` and only the
    2nd+ spaces as ``<text:s/>``, which ``common/body.xsl:40-65`` (``write-breakable-whitespace``)
    emits as ``&#160;`` followed by alternating ``' '`` / ``&#160;``. Only at paragraph
    start (``bPrevCharIsSpace=true``) does an artifact run begin with ``\\xa0``.
    *prev_char* is the character immediately before *text* (``""`` at paragraph start,
    ``" "`` after an ASCII space, or another character mid-paragraph). Requiring an
    offset-0 run with ``prev_char in ("", " ")`` or ``run[0] == ' '`` preserves real NBSPs
    followed by a space (e.g. ``Section 4.\\xa0 The``) and ``text:tab`` runs (``body.xsl:69``).
    Real leading NBSP and ``a \\xa0b`` cannot be distinguished from ``text:s`` in XHTML and
    are an accepted cost.
    """
    if "\xa0" not in text:
        return []
    offsets: list[int] = []
    for m in _SPACE_RUN_RE.finditer(text):
        run = m.group(0)
        if "\xa0" not in run:
            continue
        if (m.start() == 0 and prev_char in ("", " ")) or run[0] == " ":
            run_start = m.start()
            for idx, ch in enumerate(run):
                if ch == "\xa0":
                    offsets.append(run_start + idx)
    return offsets


def normalize_nbsp_text(text: str, *, prev_char: str = "") -> str:
    """Apply ``nbsp_space_offsets`` to plain text *text*, one paragraph per line.

    *prev_char* is the character immediately before the insertion point (``""`` at
    paragraph start, ``" "`` after an ASCII space, or another character mid-paragraph)
    so leading ``\\xa0`` matches ``_normalize_para_nbsp``'s rule.
    """
    if "\xa0" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    for idx, line in enumerate(lines):
        offsets = nbsp_space_offsets(line, prev_char=prev_char if idx == 0 else "")
        if not offsets:
            out.append(line)
            continue
        chars = list(line)
        for pos in offsets:
            chars[pos] = " "
        out.append("".join(chars))
    return "\n".join(out)


def normalize_replaced_nbsp(old_text: str, new_text: str, *, prev_char: str = "") -> str:
    """Normalize echoed ``\\xa0`` artifacts in *new_text* without altering NBSPs already in *old_text*."""
    if "\xa0" not in new_text:
        return new_text
    if "\xa0" not in old_text:
        return normalize_nbsp_text(new_text, prev_char=prev_char)
    # SequenceMatcher(autojunk=False) is quadratic (about 10 s for one edit in a 24k-char
    # paragraph), so diff only the changed middle. A replace is almost always one local edit,
    # so the common prefix and suffix are taken as unchanged document text, and an NBSP there
    # is the document's own even when an equal NBSP sits in the edited middle.
    limit = min(len(old_text), len(new_text))
    prefix_len = 0
    while prefix_len < limit and old_text[prefix_len] == new_text[prefix_len]:
        prefix_len += 1
    old_end = len(old_text)
    new_end = len(new_text)
    while old_end > prefix_len and new_end > prefix_len and old_text[old_end - 1] == new_text[new_end - 1]:
        old_end -= 1
        new_end -= 1
    mid_old = old_text[prefix_len:old_end]
    mid_new = new_text[prefix_len:new_end]
    if "\xa0" not in mid_new:
        return new_text
    if prefix_len == 0:
        mid_prev = prev_char
    else:
        last = new_text[prefix_len - 1]
        mid_prev = "" if last == "\n" else last
    out: list[str] = [new_text[:prefix_len]] if prefix_len else []
    matcher = difflib.SequenceMatcher(None, mid_old, mid_new, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        seg = mid_new[j1:j2]
        if not seg:
            continue
        if tag == "equal" or "\xa0" not in seg:
            out.append(seg)
            continue
        if j1 == 0:
            seg_prev = mid_prev
        else:
            last = out[-1][-1] if out else mid_new[j1 - 1]
            seg_prev = "" if last == "\n" else last
        out.append(normalize_nbsp_text(seg, prev_char=seg_prev))
    if new_end < len(new_text):
        out.append(new_text[new_end:])
    return "".join(out)


def char_before_range(text_range: Any) -> str:
    """Return ``""`` at paragraph start, else the character immediately before *text_range*."""
    try:
        text = text_range.getText()
        cur = text.createTextCursorByRange(text_range.getStart())
        if cur.isStartOfParagraph():
            return ""
        if cur.goLeft(1, True):
            s = cur.getString()
            return s[-1] if s else ""
    except Exception as exc:
        reraise_if_disposed(exc)
    return ""


def _normalize_para_nbsp(
    xtext: Any,
    para: Any,
    *,
    after_bound: Any = None,
    end_bound: Any = None,
    in_delete: bool = False,
) -> None:
    """Replace ordinary-space U+00A0 artifacts in *para* with ASCII spaces."""
    para_text = uno_read(lambda: para.getString(), None)
    if para_text is not None and "\xa0" not in para_text:
        return
    joined, offsets, para_portions = field_restore.paragraph_portion_map(
        para, skip_deleted=True, in_delete=in_delete,
    )
    hit_offsets = nbsp_space_offsets(joined)
    if not hit_offsets:
        return
    for hit in reversed(hit_offsets):
        cur = field_restore.paragraph_match_cursor(
            xtext, offsets, para_portions, hit, 1, expected="\xa0",
        )
        if cur is None:
            continue
        if after_bound is not None and xtext.compareRegionStarts(cur.getStart(), after_bound) >= 0:
            continue
        if end_bound is not None and xtext.compareRegionStarts(cur.getEnd(), end_bound) < 0:
            continue
        cur.setString(" ")


def normalize_imported_nbsp(
    model: Any,
    text_obj: Any,
    *,
    end: Any = None,
    after_anchor: Any = None,
    deletions: TrackedDeletions | None = None,
    depth: int = 0,
) -> None:
    """Restore ordinary spaces from U+00A0 artifacts in the imported range."""
    if depth >= field_restore.MAX_NESTED_TEXT_DEPTH:
        return
    if deletions is None:
        deletions = TrackedDeletions(model)
    try:
        # An ElementAnchor's getStart() is in the imported content, not one character before it,
        # and lies past a leading imported table. So it bounds the walk by element, not position.
        first_index = after_anchor.index if isinstance(after_anchor, ElementAnchor) else 0
        after_bound = None if after_anchor is None or isinstance(after_anchor, ElementAnchor) else after_anchor.getStart()
        end_bound = end.getStart() if end is not None else None
        if after_bound is not None and end_bound is not None:
            range_cur = text_obj.createTextCursorByRange(after_bound)
            range_cur.gotoRange(end_bound, True)
            if range_cur.isCollapsed():
                return
            enum = range_cur.createEnumeration()
        else:
            enum = text_obj.createEnumeration()
        if enum is None:
            return
        for el in itertools.islice(iter_elements(enum), first_index, None):
            if el is None:
                break
            if supports_service(el, "com.sun.star.text.TextTable"):
                anchor = uno_read(lambda: el.getAnchor(), None)
                anchor_start = uno_read(lambda: anchor.getStart(), None) if anchor is not None else None
                if anchor_start is not None:
                    if end_bound is not None and text_obj.compareRegionStarts(anchor_start, end_bound) != 1:
                        continue
                    if after_bound is not None and text_obj.compareRegionStarts(anchor_start, after_bound) >= 0:
                        continue
                cell_names: tuple[str, ...] | list[str] = uno_read(lambda: el.getCellNames(), ()) or ()
                for name in cell_names:
                    cell = uno_read(lambda: el.getCellByName(name), None)
                    if cell is not None:
                        normalize_imported_nbsp(model, cell, deletions=deletions, depth=depth + 1)
                continue
            if end_bound is not None and text_obj.compareRegionStarts(el.getStart(), end_bound) != 1:
                continue
            in_delete = deletions.state_at(el).in_delete if deletions else False
            _normalize_para_nbsp(
                text_obj, el, after_bound=after_bound, end_bound=end_bound, in_delete=in_delete,
            )
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("normalize_imported_nbsp enumeration failed: %s", exc)
