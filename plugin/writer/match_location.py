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
"""Where a match sits (table cell, text box, index, note, header/footer, body) and its paragraph text, and which header and footer a page shows."""

from __future__ import annotations

import logging
from typing import Any, Iterator

from plugin.doc.text_helpers import FAILED, TrackedDeletions, get_string_without_tracked_deletions, jump_view_cursor_to_page
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.uno_context import uno_same
from plugin.writer import edit_locks
from plugin.writer.shape_text_search import iter_text_frame_names

log = logging.getLogger("writeragent.writer")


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
_HEADER_FOOTER_TEXT_PROPS: tuple[tuple[str, str, str], ...] = (
    ("HeaderText", "header", "header"), ("HeaderTextLeft", "header", "header"),
    ("HeaderTextRight", "header", "header"), ("HeaderTextFirst", "header", "first-page header"),
    ("FooterText", "footer", "footer"), ("FooterTextLeft", "footer", "footer"),
    ("FooterTextRight", "footer", "footer"), ("FooterTextFirst", "footer", "first-page footer"),
)


def iter_header_footer_texts(doc: Any) -> Iterator[tuple[Any, str, str, Any]]:
    """Yield (page_style, kind, region_label, xtext) for enabled header/footer regions on in-use page styles.

    *kind* is ``"header"`` or ``"footer"``; *region_label* is the wording shown to the model.
    """
    try:
        styles = doc.getStyleFamilies().getByName("PageStyles")
        for i in range(int(styles.getCount())):
            st = styles.getByIndex(i)
            try:
                if not st.isInUse():
                    continue
            except Exception as exc:
                reraise_if_disposed(exc)
                log.debug("iter_header_footer_texts: isInUse failed", exc_info=True)
            for attr, kind, region in _HEADER_FOOTER_TEXT_PROPS:
                try:
                    xtext = getattr(st, attr, None)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("iter_header_footer_texts: %s unreadable: %s", attr, exc)
                    continue
                if xtext is not None:
                    yield st, kind, region, xtext
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("iter_header_footer_texts: page-style walk failed", exc_info=True)


# One row each for header and footer: (on, shared, shared text, first, left, right).
_PAGE_HF_SPEC: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("HeaderIsOn", "HeaderIsShared", "HeaderText", "HeaderTextFirst", "HeaderTextLeft", "HeaderTextRight"),
    ("FooterIsOn", "FooterIsShared", "FooterText", "FooterTextFirst", "FooterTextLeft", "FooterTextRight"),
)


def _page_style_name_at(vc: Any, lo_page: int) -> str | None:
    """Page style of 1-based *lo_page*, moving the view cursor there, or ``None`` for a missing page."""
    if jump_view_cursor_to_page(vc, lo_page - 1) is not None:
        return None
    return vc.getPropertyValue("PageStyleName")


def page_header_footer_texts(doc: Any, vc: Any, lo_page: int) -> list[Any] | None:
    """Enabled header/footer ``XText`` objects shown on 1-based *lo_page*, or ``None`` if unavailable.

    Moves the view cursor, so the caller restores it.
    """
    try:
        style_name = _page_style_name_at(vc, lo_page)
        if style_name is None:
            return None
        style = doc.getStyleFamilies().getByName("PageStyles").getByName(style_name)
        first_is_shared = bool(style.getPropertyValue("FirstIsShared"))
        is_first = lo_page == 1 or (not first_is_shared and _page_style_name_at(vc, lo_page - 1) != style_name)
        texts: list[Any] = []
        for on_prop, shared_prop, base_prop, first_prop, left_prop, right_prop in _PAGE_HF_SPEC:
            if not style.getPropertyValue(on_prop):
                continue
            if is_first and not first_is_shared:
                prop = first_prop
            elif not style.getPropertyValue(shared_prop):
                prop = right_prop if lo_page % 2 == 1 else left_prop
            else:
                prop = base_prop
            xtext = style.getPropertyValue(prop)
            if xtext is not None:
                texts.append(xtext)
        return texts
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("Failed to read page %s header/footer texts: %s", lo_page, exc)
        return None


def _find_page_style_label(doc: Any, text_obj: Any) -> str | None:
    for st, _kind, region, region_text in iter_header_footer_texts(doc):
        if uno_same(region_text, text_obj):
            name = _safe_name(st)
            return "%s (page style '%s')" % (region, name) if name else region
    return None


class WriterHeaderFooterLookup:
    """Resolve whether a Writer shape is anchored in a header or footer, caching page-style regions."""

    _doc: Any
    _regions: list[tuple[str, Any]] | None
    _frames: list[Any] | None

    def __init__(self, doc: Any) -> None:
        self._doc = doc
        self._regions = None
        self._frames = None

    def _load_regions(self) -> list[tuple[str, Any]]:
        if self._regions is None:
            self._regions = [(kind, xtext) for _st, kind, _region, xtext in iter_header_footer_texts(self._doc)]
        return self._regions

    def region(self, shape: Any) -> tuple[str, Any] | None:
        """Return ``('header' | 'footer' | 'header or footer', xtext)`` for *shape*, or ``None``."""
        anchor = uno_read(lambda: shape.getAnchor(), None)
        if anchor is None:
            return None
        anchor_text = uno_read(lambda: anchor.getText(), None)
        if anchor_text is None:
            return None
        impl = uno_read(lambda: anchor_text.getImplementationName(), "")
        if impl == "SwXHeadFootText":
            for kind, xtext in self._load_regions():
                if uno_same(xtext, anchor_text):
                    return kind, xtext
            return "header or footer", anchor_text
        if impl == "SwXCell":
            return self._cell_region(anchor)
        elif impl == "SwXTextFrame":
            return self.region(anchor_text)
        return None

    def location(self, shape: Any) -> str | None:
        """Return ``'header'``, ``'footer'``, ``'header or footer'``, or ``None``."""
        found = self.region(shape)
        return found[0] if found is not None else None

    def _cell_region(self, anchor: Any) -> tuple[str, Any] | None:
        """The region of an anchor in a table cell, however deeply the table is nested.

        ``createTextCursorByRange`` returns a cursor only for a range inside that header, footer or frame
        (``SwXHeadFootText::createXTextCursorByRangeImpl`` in sw/source/core/unocore/unotext.cxx,
        ``SwXTextFrame::createXTextCursorByRangeImpl`` in sw/source/core/unocore/unoframe.cxx).
        """
        for kind, xtext in self._load_regions():
            if uno_read(lambda: xtext.createTextCursorByRange(anchor), None) is not None:
                return kind, xtext
        if self._frames is None:
            # getTextFrames() does not list the frames of Word text boxes, so go by name.
            frames = self._doc.getTextFrames()
            self._frames = [frames.getByName(name) for name in iter_text_frame_names(self._doc)]
        for frame in self._frames:
            if uno_read(lambda: frame.createTextCursorByRange(anchor), None) is not None:
                return self.region(frame)
        return None


def _header_footer_label(
    text_obj: Any, doc: Any, label_cache: dict[int, tuple[Any, str]] | None = None,
) -> str | None:
    """ImplementationName == "SwXHeadFootText" is the discriminator because header/footer text
    is its own XText and there is no header/footer service to query. Body, cells, and frames use
    other implementation names.
    """
    if uno_read(lambda: getattr(text_obj, "ImplementationName", "") != "SwXHeadFootText", True):
        return None
    if label_cache is not None:
        cached = label_cache.get(id(text_obj))
        if cached is not None:
            return cached[1]
    result = _find_page_style_label(doc, text_obj)
    if result is None:
        result = "header or footer"
    if label_cache is not None:
        # Keep text_obj alive as long as its id is a key so Python cannot reuse the id for another proxy.
        label_cache[id(text_obj)] = (text_obj, result)
    return result


def _text_and_cursor(found: Any) -> tuple[Any, Any]:
    """*found*'s XText and a cursor at its start."""
    text = found.getText()
    return text, text.createTextCursorByRange(found.getStart())


def document_has_indexes(doc: Any) -> bool:
    """True when *doc* has a document index such as a TOC (``is True`` keeps a test mock from counting)."""
    return uno_read(lambda: doc.getDocumentIndexes().hasElements() is True, False)


def describe_match_location(
    found: Any, doc: Any, label_cache: dict[int, tuple[Any, str]] | None = None, *, has_indexes: bool | None = None,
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
        index = edit_locks.enclosing_index(cur)
        if index is not None:
            name = _safe_name(index)
            return "index '%s'" % name if name else "an index"
    # A note's text is the SwXFootnote itself (SwXFootnote::getImplementationName,
    # sw/source/core/unocore/unoftn.cxx), so one read tells a note from body text.
    if uno_read(lambda: text.getImplementationName() == "SwXFootnote", False):
        return edit_locks.note_label(text)
    hf = _header_footer_label(text, doc, label_cache=label_cache)
    if hf:
        return hf
    return "body"


class LocationLabeler:
    """Labels match locations (body, table cell, text box, index, footnote, header/footer) with cached lookups."""

    doc: Any
    _cache: dict[int, tuple[Any, str]]
    _has_indexes: bool | None

    def __init__(self, doc: Any) -> None:
        self.doc = doc
        self._cache = {}
        self._has_indexes = None

    @property
    def has_indexes(self) -> bool:
        if self._has_indexes is None:
            self._has_indexes = document_has_indexes(self.doc)
        return self._has_indexes

    def describe(self, found: Any) -> str:
        return describe_match_location(found, self.doc, label_cache=self._cache, has_indexes=self.has_indexes)


def enclosing_paragraph_text(found: Any, deletions: TrackedDeletions) -> str:
    def paragraph() -> str:
        text, cur = _text_and_cursor(found)
        end_cur = text.createTextCursorByRange(found.getEnd())
        cur.gotoStartOfParagraph(False)
        end_cur.gotoEndOfParagraph(False)
        cur.gotoRange(end_cur.getEnd(), True)
        return get_string_without_tracked_deletions(
            cur, deletions.state_at(cur), merge_deleted_breaks=True
        )

    para = uno_read(paragraph, FAILED)
    if para is not FAILED:
        return para
    return uno_read(lambda: found.getString(), "")
