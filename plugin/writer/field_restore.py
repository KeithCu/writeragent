# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Swap and restore XHTML field placeholders across Writer HTML imports.

LibreOffice XHTML export of Writer fields produces titled <span> tags
(e.g. <span title="page-number"/>). StarWriter import drops these spans.
These helpers rewrite exported field spans to placeholders before import and
restore them back into live UNO text fields afterwards.
"""

from __future__ import annotations

from bisect import bisect_right
from html import unescape as html_unescape
import logging
import re
import uuid
from typing import Any
from urllib.parse import quote as url_quote, unquote as url_unquote

import uno

from plugin.doc.text_helpers import FAILED, go_right, iter_elements, iter_portions
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service, uno_same
from .html_export import (
    CHAPTER_FORMAT_NAMES,
    CHAPTER_FORMAT_VALS,
    FILE_FORMAT_NAMES,
    FILE_FORMAT_VALS,
    PAGE_FIELD_SERVICES,
    PAGE_NUMBER_NUMBERING_TYPE_NAMES,
    PAGE_NUMBER_NUMBERING_TYPE_VALS,
)

log = logging.getLogger("writeragent.writer")


# XHTML export of Writer fields (body and copied header XText) is a titled
# span, e.g. ``<span title="page-number"/>``. StarWriter HTML import drops
# those spans (probed: no TextField after insert). Swap in a token the
# filter keeps, import, then replace the token with a real field.
#
# LO's XHTML filter (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl)
# sets ``title`` to ``local-name()`` of the ODF field element. Full list
# LO can emit (kept here so widening the map is a one-place edit):
#   author-initials, author-name, chapter, character-count, creation-date,
#   creation-time, creator, date, description, editing-cycles,
#   editing-duration, file-name, image-count, initial-creator, keywords,
#   modification-date, modification-time, object-count, page-continuation,
#   page-count, page-number, paragraph-count, print-date, print-time,
#   printed-by, sender-city, sender-company, sender-country, sender-email,
#   sender-fax, sender-firstname, sender-initials, sender-lastname,
#   sender-phone-private, sender-phone-work, sender-position,
#   sender-postal-code, sender-state-or-province, sender-street,
#   sender-title, sheet-name, subject, table-count, time, title,
#   user-defined, word-count
#
# Restore only a letterhead-useful subset for now (page/date plus chapter,
# author, file name, doc title/subject). Extending ``_FIELD_TITLE_TO_SERVICE``
# is intentional and easy when a real bug arrives. GetReference / cross-ref is
# a separate loss class (different markup, not this XSLT ``title=`` path).
_TAG_BODY = r'(?:"[^"]*"|\'[^\']*\'|[^>"\'])*'
_FIELD_SPAN_OPEN_RE = re.compile(r'<span\b' + _TAG_BODY + r'>', re.IGNORECASE)
_SPAN_TAG_RE = re.compile(r'<span\b' + _TAG_BODY + r'>|</span\s*>', re.IGNORECASE)
_ATTR_RE = re.compile(r'([\w:.-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_FIELD_TOKEN_RE = re.compile(
    r"\[\[WA-FIELD:([a-zA-Z0-9]+):([a-z-]+)(?:\|([^\]]+))?\]\]",
    re.IGNORECASE,
)
_FIELD_TITLE_TO_SERVICE = {
    **PAGE_FIELD_SERVICES,
    "time": "com.sun.star.text.textfield.DateTime",
    "date": "com.sun.star.text.textfield.DateTime",
    "chapter": "com.sun.star.text.textfield.Chapter",
    "author-name": "com.sun.star.text.textfield.Author",
    "author-initials": "com.sun.star.text.textfield.Author",
    "file-name": "com.sun.star.text.textfield.FileName",
    "title": "com.sun.star.text.textfield.docinfo.Title",
    "subject": "com.sun.star.text.textfield.docinfo.Subject",
}

_FIELD_FLAG_PROPERTIES: dict[str, tuple[str, bool]] = {
    "date": ("IsDate", True),
    "time": ("IsDate", False),
    "author-name": ("FullName", True),
    "author-initials": ("FullName", False),
}

_PAGE_NUMBER_SUBTYPE_VALS: dict[str, str] = {
    "0": "PREV",
    "1": "CURRENT",
    "2": "NEXT",
}

_MAX_NESTED_TEXT_DEPTH = 4


def _matching_span_end(html: str, start_pos: int) -> int | None:
    """Find the end offset of the matching </span> for an open span tag starting at start_pos."""
    depth = 1
    for m in _SPAN_TAG_RE.finditer(html, start_pos):
        tag_text = m.group(0)
        if tag_text.startswith("</"):
            depth -= 1
            if depth == 0:
                return m.end()
        else:
            # Open span tag. Self-closing spans do not increase depth.
            is_self_closing = tag_text[:-1].rstrip().endswith("/")
            if not is_self_closing:
                depth += 1
    return None


def _parse_enum_attr(
    raw: str,
    names_by_val: dict[int, str],
    valid_vals: dict[str, int],
    default: str,
    label: str,
) -> str:
    token = raw.strip().upper()
    if token in valid_vals:
        return token
    if token.isdigit() and int(token) in names_by_val:
        return names_by_val[int(token)]
    log.warning("Unknown %s attribute %r, defaulting to %s", label, raw, default)
    return default


def _field_token(field_nonce: str, title: str, attrs: dict[str, str]) -> str:
    props = []
    if title == "page-number":
        st_raw = attrs.get("data-subtype")
        if st_raw is not None:
            st_raw_upper = st_raw.strip().upper()
            st_name = _PAGE_NUMBER_SUBTYPE_VALS.get(st_raw_upper, st_raw_upper)
            if st_name not in ("PREV", "CURRENT", "NEXT"):
                log.warning("Unknown PageNumber SubType attribute %r, defaulting to CURRENT", st_raw)
                st_name = "CURRENT"
            if st_name != "CURRENT":
                props.append(f"subtype={st_name}")
        off_raw = attrs.get("data-offset")
        if off_raw is not None:
            try:
                off_val = int(off_raw)
                if off_val != 0:
                    props.append(f"offset={off_val}")
            except ValueError:
                pass
    if title in PAGE_FIELD_SERVICES:
        num_raw = attrs.get("data-numbering-type")
        if num_raw is not None:
            nt_name = _parse_enum_attr(
                num_raw, PAGE_NUMBER_NUMBERING_TYPE_NAMES, PAGE_NUMBER_NUMBERING_TYPE_VALS, "ARABIC", "field NumberingType",
            )
            if nt_name != "ARABIC":
                props.append(f"numbering_type={nt_name}")
    elif title == "file-name":
        ff_raw = attrs.get("data-file-format")
        if ff_raw is not None:
            ff_name = _parse_enum_attr(ff_raw, FILE_FORMAT_NAMES, FILE_FORMAT_VALS, "FULL", "FileName FileFormat")
            if ff_name != "FULL":
                props.append(f"file_format={ff_name}")
        if attrs.get("data-fixed", "").strip().lower() in ("true", "1"):
            props.append("fixed=1")
            if "data-content" in attrs:
                props.append(f"content={url_quote(attrs['data-content'], safe='')}")
    elif title in ("date", "time"):
        if attrs.get("data-fixed", "").strip().lower() in ("true", "1"):
            props.append("fixed=1")
            dt_raw = attrs.get("data-datetime", "").strip()
            if dt_raw:
                props.append(f"datetime={dt_raw}")
    elif title in ("author-name", "author-initials"):
        if attrs.get("data-fixed", "").strip().lower() in ("true", "1"):
            props.append("fixed=1")
            if "data-content" in attrs:
                props.append(f"content={url_quote(attrs['data-content'], safe='')}")
    elif title == "chapter":
        cf_raw = attrs.get("data-chapter-format")
        if cf_raw is not None:
            cf_name = _parse_enum_attr(cf_raw, CHAPTER_FORMAT_NAMES, CHAPTER_FORMAT_VALS, "NAME", "Chapter ChapterFormat")
            if cf_name != "NAME":
                props.append(f"chapter_format={cf_name}")
        lvl_raw = attrs.get("data-level")
        if lvl_raw is not None:
            try:
                lvl_val = int(lvl_raw)
                if lvl_val != 0:
                    props.append(f"level={lvl_val}")
            except ValueError:
                pass

    prop_str = ("|" + "|".join(props)) if props else ""
    return f"[[WA-FIELD:{field_nonce}:{title}{prop_str}]]"


def rewrite_exported_field_spans(html: str, nonce: str | None = None) -> str:
    """Replace XHTML field spans with placeholders the HTML import will keep."""
    if not html or not _FIELD_SPAN_OPEN_RE.search(html):
        return html

    field_nonce = nonce if nonce is not None else uuid.uuid4().hex[:8]

    out_chunks = []
    pos = 0

    for m in _FIELD_SPAN_OPEN_RE.finditer(html):
        if m.start() < pos:
            continue
        tag_str = m.group(0)
        # Parse attributes with lowercased names
        attrs = {}
        for attr_m in _ATTR_RE.finditer(tag_str):
            name = attr_m.group(1).lower()
            val = attr_m.group(2) if attr_m.group(2) is not None else attr_m.group(3)
            attrs[name] = html_unescape(val)

        title = attrs.get("title", "").strip().lower()
        if title not in _FIELD_TITLE_TO_SERVICE:
            continue

        is_self_closing = tag_str[:-1].rstrip().endswith("/")
        if is_self_closing:
            end: int | None = m.end()
        else:
            end = _matching_span_end(html, m.end())
        if end is None:
            continue

        tok = _field_token(field_nonce, title, attrs)
        out_chunks.append(html[pos:m.start()])
        out_chunks.append(tok)
        pos = end

    out_chunks.append(html[pos:])
    return "".join(out_chunks)


def _page_field_properties(title: str, props: dict[str, str]) -> list[tuple[str, Any]]:
    # LibreOffice creates both fields with NumberingType 0 (CHARS_UPPER_LETTER), which
    # shows three pages as "C", so NumberingType is always set.
    pairs: list[tuple[str, Any]] = [
        ("NumberingType", PAGE_NUMBER_NUMBERING_TYPE_VALS[props.get("numbering_type", "ARABIC")]),
    ]
    if title == "page-number":
        pairs += [
            ("SubType", uno.Enum("com.sun.star.text.PageNumberType", props.get("subtype", "CURRENT"))),
            ("Offset", int(props.get("offset", "0"))),
        ]
    return pairs


def _parse_uno_datetime(dt_str: str) -> Any:
    """Parse YYYY-MM-DDTHH:MM:SS into a com.sun.star.util.DateTime struct."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})", dt_str)
    if not m:
        return None
    dt: Any = uno.createUnoStruct("com.sun.star.util.DateTime")
    dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes, dt.Seconds = (int(g) for g in m.groups())
    return dt


def _restored_field_properties(title: str, props: dict[str, str]) -> list[tuple[str, Any]]:
    if title in PAGE_FIELD_SERVICES:
        return _page_field_properties(title, props)
    pairs: list[tuple[str, Any]] = [_FIELD_FLAG_PROPERTIES[title]] if title in _FIELD_FLAG_PROPERTIES else []
    if title == "file-name":
        if "file_format" in props and props["file_format"] in FILE_FORMAT_VALS:
            pairs.append(("FileFormat", FILE_FORMAT_VALS[props["file_format"]]))
        if props.get("fixed") == "1":
            pairs.append(("IsFixed", True))
            if "content" in props:
                pairs.append(("CurrentPresentation", url_unquote(props["content"])))
    elif title in ("date", "time"):
        if props.get("fixed") == "1":
            pairs.append(("IsFixed", True))
            if "datetime" in props:
                dt_val = _parse_uno_datetime(props["datetime"])
                if dt_val is not None:
                    pairs.append(("DateTimeValue", dt_val))
    elif title in ("author-name", "author-initials"):
        if props.get("fixed") == "1":
            pairs.append(("IsFixed", True))
            if "content" in props:
                val = url_unquote(props["content"])
                pairs.append(("Content", val))
                pairs.append(("CurrentPresentation", val))
    elif title == "chapter":
        if "chapter_format" in props and props["chapter_format"] in CHAPTER_FORMAT_VALS:
            pairs.append(("ChapterFormat", CHAPTER_FORMAT_VALS[props["chapter_format"]]))
        if "level" in props:
            pairs.append(("Level", int(props["level"])))
    return pairs


def _insert_restored_field(model: Any, text_range: Any, title: str, props: dict[str, str] | None = None) -> None:
    service = _FIELD_TITLE_TO_SERVICE.get(title)
    if not service:
        raise ToolExecutionError("Could not restore the %s field." % title)
    try:
        field = model.createInstance(service)
    except Exception as e:
        reraise_if_disposed(e)
        log.debug("_insert_restored_field createInstance failed for %s: %s", service, e)
        raise ToolExecutionError("Could not restore the %s field." % title) from e
    pairs = _restored_field_properties(title, props or {})
    for name, value in pairs:
        try:
            field.setPropertyValue(name, value)
        except Exception as e:
            reraise_if_disposed(e)
            log.debug("_insert_restored_field failed to set %s for %s: %s", name, title, e)
            raise ToolExecutionError("Could not restore the %s field." % title) from e
    try:
        text = text_range.getText()
        cursor = text.createTextCursorByRange(text_range)
        placeholder = cursor.getString()
        cursor.setString("")
        try:
            text.insertTextContent(cursor, field, False)
        except Exception:
            # insertTextContent failed after the token was cleared. page_set
            # does not undo the header text, so put the placeholder back.
            try:
                cursor.setString(placeholder)
            except Exception:
                log.exception(
                    "_insert_restored_field: insert failed and the %s placeholder could not be restored",
                    title,
                )
            raise
    except Exception as e:
        reraise_if_disposed(e)
        log.debug("_insert_restored_field failed title=%s", title, exc_info=True)
        raise ToolExecutionError("Could not restore the %s field." % title) from e


def _parse_field_token_props(props_str: str | None) -> dict[str, str]:
    props = {}
    if props_str:
        for p in props_str.split('|'):
            if '=' in p:
                k, v = p.split('=', 1)
                props[k] = v
    return props


def _iter_field_texts(xtext: Any, depth: int = 0):
    """Yield xtext and recurse into text tables, frames, and sections up to depth limit."""
    yield xtext
    if depth >= _MAX_NESTED_TEXT_DEPTH:
        return
    enum = uno_read(lambda: xtext.createEnumeration(), None)
    if enum is None:
        return
    for el in iter_elements(enum):
        if el is None:
            break
        # Table cells have their own XText
        is_table = supports_service(el, "com.sun.star.text.TextTable")
        if is_table:
            names: tuple[str, ...] | list[str] = uno_read(lambda: el.getCellNames(), ()) or ()
            for name in names:
                cell = uno_read(lambda: el.getCellByName(name), None)
                if cell is not None:
                    yield from _iter_field_texts(cell, depth + 1)
            continue

        # TextFrame and TextSection expose inner text via getText()
        is_frame_or_section = (
            supports_service(el, "com.sun.star.text.TextFrame")
            or supports_service(el, "com.sun.star.text.TextSection")
        )
        if is_frame_or_section:
            inner_text = uno_read(lambda: el.getText(), None)
            if inner_text is not None:
                yield from _iter_field_texts(inner_text, depth + 1)


def _first_remaining_field_token(text_obj: Any, nonce: str) -> Any:
    """Return the first remaining token as str, None if none, or FAILED if read failed."""
    for xtext in _iter_field_texts(text_obj):
        plain = uno_read(lambda: xtext.getString(), FAILED)
        if plain is FAILED:
            return FAILED
        for m in _FIELD_TOKEN_RE.finditer(plain):
            if m.group(1) == nonce:
                return m.group(0)
    return None


def find_tokens(
    text_obj: Any, prefix: str, token_re: re.Pattern[str]
) -> list[tuple[Any, re.Match[str]]]:
    """Find ``token_re`` placeholder cursors inside *text_obj*, descending into tables and frames."""
    hits: list[tuple[Any, re.Match[str]]] = []
    for xtext in _iter_field_texts(text_obj):
        plain = uno_read(lambda: xtext.getString(), "")
        if prefix not in plain:
            continue

        enum = uno_read(lambda: xtext.createEnumeration(), None)
        # An unreadable paragraph is skipped and an unreadable portion ends that paragraph,
        # while a disposed document still raises DocumentDisposedError. The outer arm
        # keeps the hits already found when a cursor step fails.
        try:
            for para in iter_elements(enum):
                para_text = uno_read(lambda: para.getString(), None)
                if para_text is not None and prefix not in para_text:
                    continue
                portions = uno_read(lambda: para.createEnumeration(), None)
                chunks: list[str] = []
                offsets: list[int] = []
                para_portions: list[Any] = []
                pos = 0
                for portion, kind in iter_portions(portions):
                    if kind is None:
                        break
                    if kind == "TextField":
                        chunk = "\x00"
                    else:
                        chunk = uno_read(lambda: portion.getString(), "")
                    if chunk:
                        chunks.append(chunk)
                        offsets.append(pos)
                        para_portions.append(portion)
                        pos += len(chunk)
                # LibreOffice exports a soft page break as its own portion
                # (unoportenum.cxx:lcl_ExportSoftPageBreak), so a token laid out across two
                # pages is several portions. Match over the joined paragraph and start the
                # cursor from the portion holding the token's first character so offsets stay
                # local to that portion.
                joined = "".join(chunks)
                for m in token_re.finditer(joined):
                    tok = m.group(0)
                    if not tok.startswith(prefix):
                        continue
                    idx = bisect_right(offsets, m.start()) - 1
                    cur = xtext.createTextCursorByRange(para_portions[idx].getStart())
                    if not go_right(cur, m.start() - offsets[idx], False):
                        continue
                    if cur.goRight(len(tok), True) is False:
                        continue
                    if cur.getString() != tok:
                        continue
                    hits.append((cur, m))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("find_tokens enumeration failed: %s", exc)
    return hits


def _restore_fields_by_cursor(model: Any, text_obj: Any, nonce: str) -> int:
    """Replace ``[[WA-FIELD:…]]`` tokens inside *text_obj* without document search.

    Selects tokens from portion ranges per XText, descending into table cells
    and frames so unused-style headers or nested structures are fully restored.
    """
    prefix = f"[[WA-FIELD:{nonce}:"
    hits = find_tokens(text_obj, prefix, _FIELD_TOKEN_RE)
    # Inserting a field at the end of an earlier token's cursor extends that cursor,
    # so restoring last-first would delete an adjacent field.
    for cursor, m in hits:
        title = m.group(2).lower()
        props = _parse_field_token_props(m.group(3))
        _insert_restored_field(model, cursor, title, props)

    return len(hits)


def restore_field_placeholders(model: Any, text_obj: Any, nonce: str) -> int:
    """Turn ``[[WA-FIELD:…]]`` tokens back into UNO fields.

    Walks *text_obj* first: ``findFirst`` misses a header/footer on a page style
    no page is using (a cloned page style). The document search is the fallback
    when the cursor walk leaves a token.
    """
    walked = _restore_fields_by_cursor(model, text_obj, nonce=nonce)
    remaining = _first_remaining_field_token(text_obj, nonce)
    if remaining is None:
        return walked

    restored = walked

    sd = model.createSearchDescriptor()
    sd.SearchRegularExpression = True

    nonce_pat = re.escape(nonce)
    titles_pat = "|".join(_FIELD_TITLE_TO_SERVICE)
    sd.SearchString = r"\[\[WA-FIELD:" + nonce_pat + r":(?:" + titles_pat + r")(?:\|[^\]]+)?\]\]"
    found = model.findFirst(sd)
    is_body = uno_same(text_obj, model.getText())

    while found is not None:
        in_region = is_body or uno_same(found.getText(), text_obj)

        props: dict[str, str] = {}
        field_title = ""
        token = found.getString()
        match = _FIELD_TOKEN_RE.match(token)
        if match and match.group(1) == nonce:
            field_title = match.group(2).lower()
            props = _parse_field_token_props(match.group(3))

        nxt = model.findNext(found.getEnd(), sd)

        if in_region and field_title:
            _insert_restored_field(model, found, field_title, props)
            restored += 1

        found = nxt

    remaining = _first_remaining_field_token(text_obj, nonce)

    if isinstance(remaining, str):
        raise ToolExecutionError(
            f"The header/footer region was imported, but field placeholder {remaining} remains visible in the document."
        )
    return restored
