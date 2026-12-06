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
"""Where a match sits (table cell, text box, index, note, header/footer, body), and its paragraph text."""

from __future__ import annotations

import logging
from typing import Any, Iterator

from plugin.doc.text_helpers import FAILED, TrackedDeletions, get_string_without_tracked_deletions
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service, uno_same
from plugin.writer import html_import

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
_HEADER_FOOTER_TEXT_PROPS: tuple[tuple[str, str], ...] = (
    ("HeaderText", "header"), ("HeaderTextLeft", "header"), ("HeaderTextRight", "header"),
    ("HeaderTextFirst", "first-page header"),
    ("FooterText", "footer"), ("FooterTextLeft", "footer"), ("FooterTextRight", "footer"),
    ("FooterTextFirst", "first-page footer"),
)


def iter_header_footer_texts(doc: Any) -> Iterator[tuple[Any, str, Any]]:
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
                log.debug("iter_header_footer_texts: isInUse failed", exc_info=True)
            for attr, region in _HEADER_FOOTER_TEXT_PROPS:
                try:
                    xtext = getattr(st, attr, None)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("iter_header_footer_texts: %s unreadable: %s", attr, exc)
                    continue
                if xtext is not None:
                    yield st, region, xtext
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("iter_header_footer_texts: page-style walk failed", exc_info=True)


def _find_page_style_label(doc: Any, text_obj: Any) -> str | None:
    for st, region, region_text in iter_header_footer_texts(doc):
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
