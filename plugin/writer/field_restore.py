# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Swap and restore XHTML field placeholders across Writer HTML imports,
and restore flattened User and cross-reference fields after recorded writes.

LibreOffice XHTML export of Writer fields produces titled <span> tags
(e.g. <span title="page-number"/>). StarWriter import drops these spans.
These helpers rewrite exported field spans to placeholders before import and
restore them back into live UNO text fields afterwards. User fields and
GetReference cross-references have no titled span in XHTML (value-of plain text
and ``<a href>``), so recorded whole-paragraph, ``full_document``, inline, and
partial writes snapshot them before striking and copy unchanged ones back into
the imported content. Fields inside tables that a block write re-imports stay
static because any post-import cell edit splits the write's Insert redline per
section (``SwRedlineTable::InsertWithValidRanges``, ``sw/source/core/doc/docredln.cxx``).
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
import datetime
from html import unescape as html_unescape
import logging
import re
import uuid
from typing import Any, NamedTuple, Sequence, TYPE_CHECKING
from urllib.parse import quote as url_quote, unquote as url_unquote

import uno

from plugin.doc.text_helpers import (
    FAILED,
    TrackedDeletions,
    cell_paragraphs,
    enumerable_range,
    go_right,
    iter_elements,
    iter_portions,
    SKIP_CHAR_STYLE_NAME_PROPS,
    set_para_props,
    textfield_service_name,
    writable_char_names,
)
from plugin.framework.errors import ToolExecutionError, best_effort, reraise_if_disposed, uno_read
from plugin.framework.uno_context import parse_uno_locale, supports_service, uno_same
from .html_export import HEADER_FIELD_SPECS, UNO_DATETIME_RE, header_field_title, read_field_span
from .range_copy import copy_field_into, field_presentation, portion_field
from .word_diff_split import common_word_affix, split_change, tokenize
from .xhtml_style_postprocess import visible_html_text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

log = logging.getLogger("writeragent.writer")


# XHTML export of Writer fields (body and copied header XText) is a titled
# span, e.g. ``<span title="page-number"/>``. StarWriter HTML import drops
# those spans (probed: no TextField after insert). Swap in a token the
# filter keeps, import, then replace the token with a real field.
#
# LO's XHTML filter (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl,
# ODF text fields template) sets ``title`` to ``local-name()`` of the ODF
# field element. Restore only the letterhead-useful subset in
# ``HEADER_FIELD_SPECS``; extend it when a real document needs another
# field, which turns that refusal into a restore. Any other title in this
# set is refused with ``FIELD_NOT_RESTORED`` so StarWriter import does not
# silently flatten it to plain text. GetReference / cross-ref is a separate
# loss class (different markup, not this XSLT ``title=`` path).
_EXPORTED_FIELD_TITLES: frozenset[str] = frozenset(
    (
        "author-initials author-name chapter character-count creation-date "
        "creation-time creator date description editing-cycles editing-duration "
        "file-name image-count initial-creator keywords modification-date "
        "modification-time object-count page-continuation page-count "
        "page-number paragraph-count print-date print-time printed-by "
        "sender-city sender-company sender-country sender-email sender-fax "
        "sender-firstname sender-initials sender-lastname sender-phone-private "
        "sender-phone-work sender-position sender-postal-code "
        "sender-state-or-province sender-street sender-title sheet-name "
        "subject table-count time title user-defined word-count"
    ).split()
)
_TAG_BODY = r'(?:"[^"]*"|\'[^\']*\'|[^>"\'])*'
_FIELD_SPAN_OPEN_RE = re.compile(r'<span\b' + _TAG_BODY + r'>', re.IGNORECASE)
_SPAN_TAG_RE = re.compile(r'<span\b' + _TAG_BODY + r'>|</span\s*>', re.IGNORECASE)
_ATTR_RE = re.compile(r'([\w:.-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_FIELD_TOKEN_RE = re.compile(
    r"\[\[WA-FIELD:([a-zA-Z0-9]+):([a-z-]+)(?:\|([^\]]+))?\]\]",
    re.IGNORECASE,
)
_FIELD_TITLE_TO_SERVICE = {
    title: spec.service for title, spec in HEADER_FIELD_SPECS.items()
}

MAX_NESTED_TEXT_DEPTH = 4


def field_token_prefix(nonce: str) -> str:
    """Placeholder prefix for *nonce*, used by the span rewrite and both restore paths (cursor walk and search fallback)."""
    return f"[[WA-FIELD:{nonce}:"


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


_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _field_token(
    field_nonce: str,
    title: str,
    attrs: dict[str, str],
    dropped_datetimes: list[str] | None = None,
) -> str:
    props: list[str] = []
    spec = HEADER_FIELD_SPECS.get(title)
    if spec is not None:
        is_fixed = attrs.get("data-fixed", "").strip().lower() in ("true", "1")
        fixed_emitted = False
        for prop in spec.props:
            if prop.kind in ("fixed_text", "fixed_datetime"):
                if not is_fixed:
                    continue
                if not fixed_emitted:
                    props.append("fixed=1")
                    fixed_emitted = True
                raw = attrs.get(prop.attr)
                if not raw:
                    continue
                if prop.kind == "fixed_text":
                    props.append(f"{prop.token_key}={url_quote(raw, safe='')}")
                else:
                    dt_raw = raw.strip()
                    if title == "date" and _DATE_ONLY_RE.fullmatch(dt_raw):
                        # A date alone means midnight. Without a value LibreOffice fills a
                        # fixed date with the current day (SwDateTimeField constructor,
                        # sw/source/core/fields/flddat.cxx:57-61).
                        dt_raw = f"{dt_raw}T00:00:00"
                    valid_dt = False
                    if UNO_DATETIME_RE.fullmatch(dt_raw):
                        try:
                            datetime.datetime.fromisoformat(dt_raw)
                            valid_dt = True
                        except ValueError:
                            pass
                    if valid_dt:
                        props.append(f"{prop.token_key}={dt_raw}")
                    elif dt_raw:
                        log.warning("Invalid field datetime attribute %r, dropping", raw)
                        if dropped_datetimes is not None:
                            dropped_datetimes.append(raw)
                continue
            raw = attrs.get(prop.attr)
            if raw is None:
                continue
            if prop.kind in ("enum_int", "page_subtype"):
                assert prop.names is not None and prop.vals is not None
                name = _parse_enum_attr(raw, prop.names, prop.vals, prop.default, prop.label)
                if name != prop.default:
                    props.append(f"{prop.token_key}={name}")
            elif prop.kind == "number_format":
                if raw:
                    props.append(f"{prop.token_key}={url_quote(raw, safe='')}")
                    loc_raw = attrs.get("data-number-format-locale", "").strip()
                    if loc_raw:
                        props.append(f"number_format_locale={url_quote(loc_raw, safe='')}")
            elif prop.kind in ("int", "level"):
                try:
                    val = int(raw)
                except ValueError:
                    continue
                if prop.kind == "level" and not 0 <= val <= 9:
                    log.warning("Out-of-range Chapter Level attribute %r, dropping", raw)
                    continue
                if val != prop.default:
                    props.append(f"{prop.token_key}={val}")

    prop_str = ("|" + "|".join(props)) if props else ""
    return f"{field_token_prefix(field_nonce)}{title}{prop_str}]]"


def restorable_field_title(field: Any) -> str:
    """Return the HEADER_FIELD_SPECS span title for live UNO *field*, or '' if unsupported."""
    if field is None:
        return ""
    return uno_read(lambda: header_field_title(field) or "", "")


def _iter_rewritable_field_spans(
    html: str,
) -> Iterator[tuple[int, int, str, dict[str, str], bool]]:
    """Yield ``(start, end, title, attrs, restorable)`` for each closed exported field span not nested inside an earlier yielded span."""
    if not html or not _FIELD_SPAN_OPEN_RE.search(html):
        return

    pos = 0
    for m in _FIELD_SPAN_OPEN_RE.finditer(html):
        if m.start() < pos:
            continue
        tag_str = m.group(0)
        attrs: dict[str, str] = {}
        for attr_m in _ATTR_RE.finditer(tag_str):
            name = attr_m.group(1).lower()
            val = attr_m.group(2) if attr_m.group(2) is not None else attr_m.group(3)
            attrs[name] = html_unescape(val)

        title = attrs.get("title", "").strip().lower()
        restorable = title in _FIELD_TITLE_TO_SERVICE
        if not restorable and title not in _EXPORTED_FIELD_TITLES:
            continue

        is_self_closing = tag_str[:-1].rstrip().endswith("/")
        end: int | None = m.end() if is_self_closing else _matching_span_end(html, m.end())
        if end is None:
            continue

        yield m.start(), end, title, attrs, restorable
        pos = end


class CarriedField(NamedTuple):
    """One restorable field span: its title, its whitespace-folded shown text, and its attributes."""

    title: str
    text: str
    attrs: dict[str, str]


def _carried_fields(html: str) -> list[CarriedField]:
    return [
        CarriedField(title, " ".join(visible_html_text(html[start:end]).split()), attrs)
        for start, end, title, attrs, restorable in _iter_rewritable_field_spans(html)
        if restorable
    ]


def carried_field_counts(html: str) -> Counter[str]:
    """Return counts of restorable field spans carried in *html*, keyed by title."""
    return Counter(field.title for field in _carried_fields(html))


def _own_token(field: CarriedField) -> str:
    """The import token *field* gets from its own attributes, for comparing what two spans ask for."""
    return _field_token("", field.title, field.attrs)


def _asks_for_live_field(span: CarriedField, live: CarriedField) -> bool:
    """True when *span* names *live*'s kind of field and sets no other value the import would write.

    ``_field_token`` decides, so attributes the import ignores or normalizes do not count as a
    change. The span's attributes are laid over the live ones, because a dropped attribute is not
    a request for another field. The fixed value is the exception: the import sees only the
    span, so a span that carries no usable value cannot ask for one. Beside a fixed live field it
    counts as the same field whatever else it changes, unless it turns ``data-fixed`` off, and
    beside a live field that is not fixed its bare ``data-fixed`` is no change.
    A date-only ``data-datetime`` for *live*'s own day stands for *live*'s value,
    because *live* may carry a time of day that a date alone does not mention.
    """
    if span.title != live.title:
        return False
    own = _own_token(span)
    live_token = _own_token(live)
    sent = span.attrs
    has_value = any(
        f"|{prop.token_key}=" in own
        for prop in HEADER_FIELD_SPECS[span.title].props
        if prop.kind in ("fixed_text", "fixed_datetime")
    )
    if not has_value and ("data-fixed" not in sent or "|fixed=1" in own):
        if "|fixed=1" in live_token:
            return True
        sent = {name: value for name, value in sent.items() if name != "data-fixed"}
    day = sent.get("data-datetime", "").strip()
    if span.title == "date" and _DATE_ONLY_RE.fullmatch(day) and live.attrs.get("data-datetime", "").startswith(day + "T"):
        sent = {**sent, "data-datetime": live.attrs["data-datetime"]}
    return _field_token("", live.title, {**live.attrs, **sent}) == live_token


def _first_edited_span(
    live: Sequence[CarriedField], carried: Sequence[CarriedField],
) -> tuple[CarriedField, CarriedField] | None:
    """Pair *carried* spans with *live* fields one to one and return the first ``(live, span)`` whose text differs.

    Unedited spans use up their field first, so what is left over is an edit or a new field.
    Spans with text come before empty ones, because an empty one fits any field of its kind.
    Within each group a span whose attributes copy a live field exactly comes first and takes
    that field, and any span that is no such copy leaves a field that an edited span copies.
    """
    unpaired = list(live)
    leftover: list[CarriedField] = []

    def _fits(span: CarriedField, field: CarriedField) -> bool:
        if not _asks_for_live_field(span, field):
            return False
        if span.text and span.text != field.text:
            return False
        token = _own_token(field)
        return _own_token(span) == token or all(_own_token(edited) != token for edited in leftover)

    live_tokens = {_own_token(field) for field in live}
    for span in sorted(carried, key=lambda s: (not s.text, _own_token(s) not in live_tokens)):
        fits = [i for i, field in enumerate(unpaired) if _fits(span, field)]
        if fits:
            own = _own_token(span)
            del unpaired[next((i for i in fits if _own_token(unpaired[i]) == own), fits[0])]
        elif span.text:
            leftover.append(span)
    for span in leftover:
        for field in unpaired:
            if _asks_for_live_field(span, field):
                return field, span
    return None


def edited_field_text(model: Any, fields: Sequence[Any], html: str) -> tuple[CarriedField, CarriedField] | None:
    """Return ``(live, carried)`` for the first span in *html* whose shown text was edited, or None.

    The import rebuilds a carried field from the span's attributes and drops the text inside
    the span, so an edit to that text alone has no effect. *fields* are the visible text fields
    in the range *html* replaces, each of which accounts for at most one span. A span counts as
    edited when its text differs from a live field that no other span accounts for, and its
    attributes still ask for that field. A span that sets another value (such as a new
    ``data-datetime`` on a fixed date) or has no live field left to stand for is written.
    """
    live = [
        shown._replace(text=" ".join(field_presentation(field).split()))
        for field in fields
        if (title := restorable_field_title(field))
        for shown in _carried_fields(read_field_span(field, title, model))
    ]
    return _first_edited_span(live, _carried_fields(html))


def fixed_value_hint(title: str) -> str:
    """Return the sentence saying which attributes make a *title* field show another value, or ''."""
    for prop in HEADER_FIELD_SPECS[title].props:
        if prop.kind in ("fixed_text", "fixed_datetime"):
            value = "YYYY-MM-DDTHH:MM:SS" if prop.kind == "fixed_datetime" else "the new text"
            return f' To make the field show another value, set data-fixed="true" and {prop.attr}="{value}" on its span.'
    return ""


def raise_if_unrestorable_field_spans(html: str) -> None:
    """Raise FIELD_NOT_RESTORED when *html* carries an exported field span outside HEADER_FIELD_SPECS."""
    unrestorable_titles = [
        title
        for _start, _end, title, _attrs, restorable in _iter_rewritable_field_spans(html)
        if not restorable
    ]
    if unrestorable_titles:
        names = ", ".join(dict.fromkeys(unrestorable_titles))
        raise ToolExecutionError(
            f"Cannot restore field span(s) ({names}); HTML import would flatten them to plain text. "
            "Leave those fields outside the replaced text (narrow the match), drop the span's "
            "title attribute to write plain text, or use page_replace_header_footer_text in a "
            "header or footer.",
            code="FIELD_NOT_RESTORED",
        )


def rewrite_exported_field_spans(
    html: str,
    nonce: str | None = None,
    *,
    dropped_datetimes: list[str] | None = None,
) -> str:
    """Replace XHTML field spans with placeholders the HTML import will keep.

    If *dropped_datetimes* is given, append each unusable non-empty ``data-datetime``
    value that was dropped so callers can warn instead of letting LibreOffice silently
    fill in the current date/time.
    """
    if not html or not _FIELD_SPAN_OPEN_RE.search(html):
        return html
    raise_if_unrestorable_field_spans(html)

    field_nonce = nonce if nonce is not None else uuid.uuid4().hex[:8]
    out_chunks: list[str] = []
    pos = 0
    for start, end, title, attrs, restorable in _iter_rewritable_field_spans(html):
        if not restorable:
            continue
        out_chunks.append(html[pos:start])
        out_chunks.append(_field_token(field_nonce, title, attrs, dropped_datetimes=dropped_datetimes))
        pos = end
    out_chunks.append(html[pos:])
    return "".join(out_chunks)


def _parse_uno_datetime(dt_str: str) -> Any:
    """Parse YYYY-MM-DDTHH:MM:SS into a com.sun.star.util.DateTime struct."""
    m = UNO_DATETIME_RE.fullmatch(dt_str)
    if not m:
        return None
    dt: Any = uno.createUnoStruct("com.sun.star.util.DateTime")
    dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes, dt.Seconds = (int(g) for g in m.groups())
    return dt


def _resolve_number_format_key(model: Any, fmt_str: str, loc_tag: str = "") -> int | None:
    """Return the NumberFormats key for *fmt_str* in *model*, adding it if absent."""
    try:
        nf = model.getNumberFormats()
        locale = parse_uno_locale(loc_tag) if loc_tag else model.getPropertyValue("CharLocale")
        key = nf.queryKey(fmt_str, locale, False)
        if key == -1:
            key = nf.addNew(fmt_str, locale)
        return int(key)
    except Exception as e:
        reraise_if_disposed(e)
        log.warning("Could not resolve NumberFormat %r (%r): %s", fmt_str, loc_tag, e)
        return None


def _restored_field_properties(
    title: str, props: dict[str, str],
) -> tuple[list[tuple[str, Any]], tuple[str, str] | None]:
    spec = HEADER_FIELD_SPECS.get(title)
    if spec is None:
        return [], None
    pairs: list[tuple[str, Any]] = [spec.fixed_flag] if spec.fixed_flag is not None else []
    number_format: tuple[str, str] | None = None
    fixed_set = False
    for prop in spec.props:
        if prop.kind in ("fixed_text", "fixed_datetime"):
            if props.get("fixed") != "1":
                continue
            if not fixed_set:
                pairs.append(("IsFixed", True))
                fixed_set = True
            if prop.token_key not in props:
                continue
            if prop.kind == "fixed_text":
                # For Author, Content and CurrentPresentation both map to FIELD_PROP_PAR1 (unomap.cxx:830-832).
                pairs.append((prop.uno_name, url_unquote(props[prop.token_key])))
            else:
                dt_val = _parse_uno_datetime(props[prop.token_key])
                if dt_val is not None:
                    pairs.append((prop.uno_name, dt_val))
        elif prop.kind == "number_format":
            raw_val = props.get(prop.token_key)
            if raw_val:
                loc_tag = url_unquote(props.get("number_format_locale", ""))
                number_format = (url_unquote(raw_val), loc_tag)
        elif prop.kind == "page_subtype":
            raw_val = props.get(prop.token_key)
            pairs.append((prop.uno_name, uno.Enum("com.sun.star.text.PageNumberType", raw_val if raw_val is not None else str(prop.default))))
        elif prop.kind in ("enum_int", "int", "level"):
            if prop.kind == "enum_int":
                assert prop.vals is not None
                raw_val = props.get(prop.token_key)
                if prop.always_set or (raw_val is not None and raw_val in prop.vals):
                    pairs.append((prop.uno_name, prop.vals[raw_val if raw_val is not None else str(prop.default)]))
            else:
                raw_val = props.get(prop.token_key)
                if prop.always_set or raw_val is not None:
                    pairs.append((prop.uno_name, int(raw_val) if raw_val is not None else int(prop.default)))
    return pairs, number_format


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
    pairs, number_format = _restored_field_properties(title, props or {})
    if number_format is not None:
        key = _resolve_number_format_key(model, *number_format)
        if key is not None:
            pairs.append(("NumberFormat", key))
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
        # StarWriter import paints the HTML size onto the placeholder run. Deleting that
        # run and inserting the field would otherwise leave the field at the paragraph size.
        char_props = direct_char_values(cursor)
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
        apply_char_values_to_field(text, cursor, char_props)
    except Exception as e:
        reraise_if_disposed(e)
        log.debug("_insert_restored_field failed title=%s", title, exc_info=True)
        raise ToolExecutionError("Could not restore the %s field." % title) from e


def direct_char_values(rng: Any) -> tuple[tuple[str, Any], ...]:
    """Direct writable Char* values on *rng*, for keeping a field or empty paragraph's size."""
    names = writable_char_names(rng)
    if not names:
        return ()
    states = rng.getPropertyStates(tuple(names))
    values = rng.getPropertyValues(tuple(names))
    return tuple(
        (name, value)
        for name, state, value in zip(names, states, values)
        if state.value == "DIRECT_VALUE" and name not in SKIP_CHAR_STYLE_NAME_PROPS
    )


# Companions that become direct when the lead property is set, keyed by that lead.
_LEAD_CHAR_COMPANIONS = (
    ("CharFontName", ("CharFontFamily", "CharFontPitch")),
    ("CharUnderline", ("CharUnderlineColor", "CharUnderlineHasColor")),
)


def _saved_char_props_after_import(
    saved: Sequence[tuple[str, Any]], imported: Sequence[tuple[str, Any]],
) -> tuple[tuple[str, Any], ...]:
    """Saved Char* values the HTML import did not replace.

    A name that is direct on the imported placeholder is treated as set by the HTML.
    Font family, pitch, and underline colour ride with the font name and underline, so
    they look imported even when the HTML never named them. When the imported lead
    equals the saved lead, those saved companions stay.
    """
    imported_vals = dict(imported)
    saved_vals = dict(saved)
    keep_companions: set[str] = set()
    for lead, companions in _LEAD_CHAR_COMPANIONS:
        if lead in imported_vals and saved_vals.get(lead) == imported_vals[lead]:
            keep_companions.update(companions)
    return tuple(
        (name, value)
        for name, value in saved
        if name not in imported_vals or name in keep_companions
    )


def apply_char_values_to_field(text: Any, cursor: Any, props: Sequence[tuple[str, Any]]) -> None:
    """Paint *props* onto the field just inserted at *cursor*.

    A field has no text run of its own. The cursor sits after the field; a field is one step.
    ``set_para_props`` types ``CharInteropGrabBag``, which Writer rejects as an untyped sequence.
    """
    if not props:
        return
    run = text.createTextCursorByRange(cursor.getEnd())
    run.goLeft(1, True)
    set_para_props(run, dict(props))


def _parse_field_token_props(props_str: str | None) -> dict[str, str]:
    props = {}
    if props_str:
        for p in props_str.split('|'):
            if '=' in p:
                k, v = p.split('=', 1)
                props[k] = v
    return props


def _holds_only_tables(xtext: Any) -> bool:
    """True for the text of a frame with no paragraph of its own, which is how a Word table with text wrapping loads.

    Its ``getString`` and ``createTextCursor`` raise "no text available" (``SwXTextFrame::createTextCursor``,
    sw/source/core/unocore/unoframe.cxx), while its enumeration gives the table.
    """
    found = False
    for el in iter_elements(uno_read(lambda: xtext.createEnumeration(), None)):
        if not supports_service(el, "com.sun.star.text.TextTable"):
            return False
        found = True
    return found


def _iter_field_texts(xtext: Any, depth: int = 0, *, model: Any = None, skip: Any = None):
    """Yield xtext and recurse into text tables and (at depth 0, when *model* is given) text frames.

    Frame walks never revisit the root text. A frame that holds only tables yields their cells
    and not itself.
    """
    yield xtext
    if depth >= MAX_NESTED_TEXT_DEPTH:
        return
    enum = uno_read(lambda: xtext.createEnumeration(), None)
    if enum is not None:
        for el in iter_elements(enum):
            if el is None:
                break
            # Table cells have their own XText.
            if supports_service(el, "com.sun.star.text.TextTable"):
                names: tuple[str, ...] | list[str] = uno_read(lambda: el.getCellNames(), ()) or ()
                for name in names:
                    cell = uno_read(lambda: el.getCellByName(name), None)
                    if cell is not None and not (
                        skip is not None and uno_read(lambda: uno_same(cell, skip), False) is True
                    ):
                        yield from _iter_field_texts(cell, depth + 1, skip=skip)

    # SwXParagraphEnumerationImpl::NextElement_Impl (sw/source/core/unocore/unoobj2.cxx:549, 640-645)
    # yields only paragraphs and tables, never anchored TextFrames. Walk model.getTextFrames() at
    # the top level so tokens inside frames (and tables inside frames) are reached too.
    if model is not None and depth == 0:
        frames = uno_read(lambda: model.getTextFrames(), None)
        if frames is not None:
            frame_names: tuple[str, ...] | list[str] = uno_read(lambda: frames.getElementNames(), ()) or ()
            for frame_name in frame_names:
                frame = uno_read(lambda: frames.getByName(frame_name), None)
                inner_text = uno_read(lambda: frame.getText(), None) if frame is not None else None
                if inner_text is not None and uno_read(lambda: uno_same(inner_text, xtext), False) is not True:
                    texts = _iter_field_texts(inner_text, depth + 1, skip=xtext)
                    if _holds_only_tables(inner_text):
                        next(texts)
                    yield from texts


def first_remaining_token(text_obj: Any, pattern: re.Pattern[str], *, model: Any) -> Any:
    """Return the first *pattern* match in *text_obj* (tables and, with *model*, frames) as str, None if none, or FAILED if a text could not be read."""
    for xtext in _iter_field_texts(text_obj, model=model):
        plain = uno_read(lambda: xtext.getString(), FAILED)
        if plain is FAILED:
            return FAILED
        match = pattern.search(plain)
        if match is not None:
            return match.group(0)
    return None


def _field_service(field: Any) -> str:
    return uno_read(lambda: textfield_service_name(field), "")


def paragraph_portion_map(
    para: Any,
    *,
    skip_deleted: bool = False,
    in_delete: bool = False,
    field_text: bool = False,
    fields_out: list[tuple[int, Any, str]] | None = None,
) -> tuple[str, list[int], list[Any]]:
    """Build ``(joined_text, portion_offsets, portions)`` for *para*.

    LibreOffice exports a soft page break as its own portion
    (``unoportenum.cxx:lcl_ExportSoftPageBreak``), so a token or space run
    can span several portions. Mapping offsets back through the owning portion
    keeps cursor steps local to that portion across fields and breaks.
    When *skip_deleted* is True, deleted text is masked as ``\\x00`` so a
    match never lands in a tracked deletion; *in_delete* seeds the Delete
    redline state at the first enumerated portion (the paragraph start, or
    the selection start of a partial paragraph).
    When *field_text* is True, ``TextField`` portions contribute their live
    presentation text (masked as ``\\x00`` when inside a tracked deletion)
    instead of a single ``\\x00`` sentinel; if *fields_out* is also given,
    each live non-empty field is appended as ``(offset, field, shown_text)``
    from that same read.
    """
    portions = uno_read(lambda: para.createEnumeration(), None)
    if portions is None:
        return "", [], []
    chunks: list[str] = []
    offsets: list[int] = []
    para_portions: list[Any] = []
    pos = 0
    for portion, kind in iter_portions(portions):
        if kind is None:
            break
        if kind == "Redline":
            if skip_deleted and uno_read(lambda: str(portion.getPropertyValue("RedlineType")), "") == "Delete":
                if not uno_read(lambda: bool(portion.getPropertyValue("IsCollapsed")), False):
                    in_delete = uno_read(lambda: bool(portion.getPropertyValue("IsStart")), False)
            continue
        if kind == "TextField":
            if field_text:
                field = portion_field(portion)
                raw = field_presentation(field) if field is not None else ""
                if skip_deleted and in_delete and raw:
                    chunk = "\x00" * len(raw)
                else:
                    chunk = raw
                    if fields_out is not None and field is not None and raw:
                        fields_out.append((pos, field, raw))
            else:
                chunk = "\x00"
        else:
            raw = uno_read(lambda: portion.getString(), "")
            chunk = "\x00" * len(raw) if (skip_deleted and in_delete and raw) else raw
        if chunk:
            chunks.append(chunk)
            offsets.append(pos)
            para_portions.append(portion)
            pos += len(chunk)
    return "".join(chunks), offsets, para_portions


def paragraph_match_cursor(
    xtext: Any,
    offsets: list[int],
    para_portions: list[Any],
    start: int,
    length: int,
    expected: str | None = None,
) -> Any | None:
    """Return a cursor over ``[start, start + length)`` in *para_portions*, or ``None``."""
    idx = bisect_right(offsets, start) - 1
    if idx < 0:
        return None
    cur = xtext.createTextCursorByRange(para_portions[idx].getStart())
    if not go_right(cur, start - offsets[idx], False):
        return None
    if cur.goRight(length, True) is False:
        return None
    if expected is not None and cur.getString() != expected:
        return None
    return cur


def find_tokens(
    text_obj: Any, prefix: str, token_re: re.Pattern[str], *, model: Any,
) -> list[tuple[Any, re.Match[str]]]:
    """Find ``token_re`` placeholder cursors inside *text_obj*, descending into tables and frames."""
    hits: list[tuple[Any, re.Match[str]]] = []
    for xtext in _iter_field_texts(text_obj, model=model):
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
                joined, offsets, para_portions = paragraph_portion_map(para)
                for m in token_re.finditer(joined):
                    tok = m.group(0)
                    if not tok.startswith(prefix):
                        continue
                    cur = paragraph_match_cursor(
                        xtext, offsets, para_portions, m.start(), len(tok), expected=tok,
                    )
                    if cur is not None:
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
    prefix = field_token_prefix(nonce)
    hits = find_tokens(text_obj, prefix, _FIELD_TOKEN_RE, model=model)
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
    # re.escape output is valid ICU too (\- is a literal), so both matchers share it.
    prefix_pat = re.escape(field_token_prefix(nonce))
    field_pat = re.compile(prefix_pat + r"[a-z-]+(?:\|[^\]]+)?\]\]", re.IGNORECASE)
    remaining = first_remaining_token(text_obj, field_pat, model=model)
    if remaining is None:
        return walked

    restored = walked

    sd = model.createSearchDescriptor()
    sd.SearchRegularExpression = True

    titles_pat = "|".join(_FIELD_TITLE_TO_SERVICE)
    sd.SearchString = prefix_pat + r"(?:" + titles_pat + r")(?:\|[^\]]+)?\]\]"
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

    remaining = first_remaining_token(text_obj, field_pat, model=model)

    if isinstance(remaining, str):
        raise ToolExecutionError(
            f"The header/footer region was imported, but field placeholder {remaining} remains visible in the document."
        )
    return restored


# Fields the XHTML export flattens (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:221
# text:user-field-get value-of; common/body.xsl:134 text:reference-ref|sequence-ref|bookmark-ref
# <a href>) and whose same-document copy_field_into keeps the shown text (User through its
# master plus NumberFormat, IsShowFormula, IsVisible, and IsFixedLanguage; GetReference through
# SourceName, ReferenceFieldSource, ReferenceFieldPart, and SequenceNumber). Any copy whose
# live presentation still differs from the original (e.g. uncopied GetReference flags) is
# removed and the static text is kept.
_FLATTENED_FIELD_SERVICES: frozenset[str] = frozenset((
    "com.sun.star.text.textfield.User",
    "com.sun.star.text.textfield.GetReference",
))


class RangeFields(NamedTuple):
    """Pre-strike snapshot of flattened-kind fields in a Writer range."""

    text: str  # paragraphs joined by "\n"; fields as shown text; struck text as "\x00"
    fields: tuple[tuple[int, Any, str], ...]  # (offset into text, field, shown text)


def range_fields(model: Any, rng: Any) -> RangeFields | None:
    """Capture live User and GetReference fields and their text offsets in *rng*.

    Returns ``None`` when *rng* holds no live flattened-kind field. Struck text and fields
    inside pending deletions are masked as ``\\x00``, and tables are skipped.
    Deletion state for the first paragraph is read at the range start, because a partial
    first paragraph enumerates only from there; later paragraphs start at their own start.
    """
    # Enumerate through enumerable_range so a cell hit yields its paragraphs. The same span
    # seeds the first paragraph's deletion state, because TrackedDeletions.state_at on the
    # hit itself would enumerate the outer table and seed from its anchor.
    span = uno_read(lambda: enumerable_range(rng), None)
    if span is None:
        return None
    enum = uno_read(lambda: span.createEnumeration(), None)
    if enum is None:
        return None
    deletions = TrackedDeletions(model)
    para_texts: list[str] = []
    fields: list[tuple[int, Any, str]] = []
    base = 0
    first = True
    for el in iter_elements(enum):
        if supports_service(el, "com.sun.star.text.TextTable"):
            first = False
            continue
        para_fields: list[tuple[int, Any, str]] = []
        # Only the first enumerated paragraph is cut to the range start
        # (SwXParagraphEnumerationImpl::NextElement_Impl, unoobj2.cxx). Its portion
        # enumeration drops redline marks before that start (lcl_ExportRedline,
        # unoportenum.cxx), so its state is read at the range start; later paragraphs
        # and any paragraph after a leading table are whole and seed from their own start.
        joined, _offsets, _portions = paragraph_portion_map(
            el,
            skip_deleted=True,
            in_delete=deletions.state_at(span if first else el).in_delete,
            field_text=True,
            fields_out=para_fields,
        )
        first = False
        for off, field, shown in para_fields:
            if _field_service(field) in _FLATTENED_FIELD_SERVICES:
                fields.append((base + off, field, shown))
        para_texts.append(joined)
        base += len(joined) + 1
    if not fields:
        return None
    return RangeFields("\n".join(para_texts), tuple(fields))


def kept_field_offsets(
    old_text: str,
    spans: Sequence[tuple[int, int]],
    new_text: str,
) -> list[int | None]:
    """Map each ``(start, end)`` span in *old_text* to its start in *new_text*, or ``None``.

    A field survives only when the write left every word of its shown text and the separators
    inside it unchanged, matching the fixed-point rule of ``surgical_replace._segment_holding``.
    In block mode (when the changed middle exceeds the word cap), only fields inside the
    unchanged word prefix or suffix survive.
    """
    result = split_change(old_text, new_text, 1.0)
    if result.mode != "surgical":
        old_words = [t for t in tokenize(old_text) if t.is_word]
        new_words = [t for t in tokenize(new_text) if t.is_word]
        prefix, suffix = common_word_affix(old_words, new_words)
        word_starts = [t.start for t in old_words]
        suffix_start = len(old_words) - suffix
        word_shift = len(new_words) - len(old_words)
        mapped_affix: list[int | None] = []
        for off, end in spans:
            if end <= off:
                mapped_affix.append(None)
                continue
            first_i = bisect_right(word_starts, off) - 1
            if first_i < 0 or old_words[first_i].end <= off:
                mapped_affix.append(None)
                continue
            last_i = bisect_right(word_starts, end - 1) - 1
            if last_i < prefix:
                j = first_i
            elif first_i >= suffix_start:
                j = first_i + word_shift
            else:
                mapped_affix.append(None)
                continue
            new_off = new_words[j].start + (off - old_words[first_i].start)
            if old_text[off:end] == new_text[new_off : new_off + (end - off)]:
                mapped_affix.append(new_off)
            else:
                mapped_affix.append(None)
        return mapped_affix
    mapped: list[int | None] = []
    for off, end in spans:
        if any(se.old_start < end and se.old_end > off for se in result.sub_edits):
            mapped.append(None)
            continue
        delta = sum(
            len(se.new_text) - (se.old_end - se.old_start)
            for se in result.sub_edits
            if se.old_end <= off
        )
        mapped.append(off + delta)
    return mapped


def _replace_span_after_end(
    text_obj: Any,
    span: Any,
    length: int,
    insert_at_end: Callable[[Any], Callable[[], None] | None],
) -> bool:
    """Insert replacement content at *span*'s end, then delete the old *length*-char span.

    *insert_at_end* returns a zero-argument rollback callable on success, or ``None`` if the
    insert was skipped or backed out. Inserting at the end lets character-formatting hints
    ending at the span expand onto the replacement (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx:1279``) while keeping a trailing nbsp replacement outside
    formatting that ended before the nbsp. Deleting from a fresh cursor at the remembered start
    avoids removing the newly inserted content (a cursor whose end equals the insert point grows
    over it); if that cursor cannot step *length* chars, the rollback removes the copy so old
    and new content are never left side by side. Recording stays on so each copy joins the
    write's Insert redline and deleting our own newly inserted text removes it outright
    (``DocumentRedlineManager::PreAppendDeleteRedline``, ``RedlineType::Insert`` +
    ``IsOwnRedline``, ``sw/source/core/doc/DocumentRedlineManager.cxx:1946``), so Reject All
    removes the copy cleanly with no duplicate.
    """
    start = span.getStart()
    at_end = text_obj.createTextCursorByRange(span.getEnd())
    rollback = insert_at_end(at_end)
    if rollback is None:
        return False
    drop = text_obj.createTextCursorByRange(start)
    if not go_right(drop, length, True):
        log.debug("_replace_span_after_end: could not select %d chars after insert; rolling back copy", length)
        rollback()
        return False
    drop.setString("")
    return True


def _restore_flat_fields_in_elems(
    model: Any,
    text_obj: Any,
    old_text: str,
    items: Sequence[tuple[int, str, Any]],
    new_elems: Sequence[Any],
    place_field: Callable[[Any, Any, str], Callable[[], None] | None],
) -> list[Any]:
    """Put flattened-kind fields back where the imported text still shows them.

    Walks *new_elems* with ``paragraph_portion_map`` (already-restored fields appear as
    ``\\x00`` so they never match), maps unchanged spans from *old_text*, and edits in reverse
    order so later replacements never shift earlier positions. *place_field* inserts one field
    at the span end and returns a rollback, or ``None`` when the copy cannot keep the shown text.
    The trailing-nbsp swap runs for every path.
    """
    para_texts: list[str] = []
    para_bases: list[int] = []
    para_maps: list[tuple[list[int], list[Any]]] = []
    base = 0
    for el in new_elems:
        if supports_service(el, "com.sun.star.text.TextTable"):
            continue
        joined, offsets, portions = paragraph_portion_map(el)
        para_texts.append(joined)
        para_bases.append(base)
        para_maps.append((offsets, portions))
        base += len(joined) + 1
    restored: list[Any] = []
    if not para_texts:
        return restored
    new_text = "\n".join(para_texts)
    # Old text spells every field as its presentation text while new text spells restored fields
    # (Date, PageNumber, ...) as one "\x00" so they never match. That mismatch produces only
    # local sub-edits around non-flattened fields, so a flattened field abutting one with no
    # separator between them stays static rather than touching the restored field.
    spans = [(off, off + len(shown)) for off, shown, _payload in items]
    mapped = kept_field_offsets(old_text, spans, new_text)

    def _insert_space(at_end: Any) -> Callable[[], None]:
        text_obj.insertString(at_end, " ", False)

        def _rollback_space() -> None:
            cur = text_obj.createTextCursorByRange(at_end.getEnd())
            if cur.goLeft(1, True):
                cur.setString("")

        return _rollback_space

    for (old_off, shown, payload), new_off in reversed(list(zip(items, mapped))):
        if new_off is None:
            continue
        para_idx = bisect_right(para_bases, new_off) - 1
        if para_idx < 0:
            continue
        offsets, portions = para_maps[para_idx]
        local = new_off - para_bases[para_idx]
        old_end = old_off + len(shown)
        new_end = new_off + len(shown)

        # ODF export writes a space after a field as <text:s/> when the preceding character was
        # a space (txtparae.cxx / txtflde.cxx), which XHTML emits as U+00A0. Fix it before the
        # field because it lies after the field in the same paragraph; the swap stands on its
        # own if the field itself cannot be restored (the original had an ordinary space there).
        if (
            old_end < len(old_text)
            and old_text[old_end] == " "
            and new_end < len(new_text)
            and new_text[new_end] == "\xa0"
        ):
            nbsp_cur = paragraph_match_cursor(
                text_obj, offsets, portions, local + len(shown), 1, expected="\xa0",
            )
            if nbsp_cur is not None:
                _replace_span_after_end(text_obj, nbsp_cur, 1, _insert_space)

        field_cur = paragraph_match_cursor(
            text_obj, offsets, portions, local, len(shown), expected=shown,
        )
        if field_cur is None:
            continue

        def _insert_field(
            at_end: Any, src: Any = payload, expected: str = shown,
        ) -> Callable[[], None] | None:
            return place_field(at_end, src, expected)

        if _replace_span_after_end(text_obj, field_cur, len(shown), _insert_field):
            restored.append(payload)
    return restored


def restore_flattened_fields(
    model: Any,
    text_obj: Any,
    old: RangeFields,
    new_elems: Sequence[Any],
) -> None:
    """Restore unchanged User and GetReference fields and fix their trailing export nbsp.

    Called by recorded whole-paragraph, ``full_document``, inline, and partial writes. Fields in
    tables that a block write re-imports stay static because a post-import cell edit splits the
    write's Insert redline per section (``SwRedlineTable::InsertWithValidRanges``,
    ``sw/source/core/doc/docredln.cxx``).
    """

    def _place_copy(at_end: Any, src: Any, expected: str) -> Callable[[], None] | None:
        created: list[Any] = []
        if not copy_field_into(model, text_obj, at_end, src, created_out=created):
            return None
        if not created:
            return None
        new_field = created[0]

        def _remove_copy() -> None:
            # SwXText::removeTextContent -> SwTextField::DeleteTextField
            # (sw/source/core/txtnode/atrfld.cxx:774) calls DeleteAndJoin, which removes
            # our own newly inserted field outright under recording. A failure propagates
            # so the write's undo group rolls the whole write back.
            text_obj.removeTextContent(new_field)

        if field_presentation(new_field) != expected:
            # GetReference starts with an empty cached expansion until fields refresh
            # (SwXTextField::attach, sw/source/core/unocore/unofield.cxx:1523-1541;
            # SwGetRefField::ExpandImpl, sw/source/core/fields/reffld.cxx:447-450).
            best_effort(
                lambda: model.getTextFields().refresh(),
                "restore_flattened_fields: refresh failed",
            )
            if field_presentation(new_field) != expected:
                _remove_copy()
                return None
        return _remove_copy

    _restore_flat_fields_in_elems(
        model,
        text_obj,
        old.text,
        [(off, shown, field) for off, field, shown in old.fields],
        new_elems,
        _place_copy,
    )


_FLAT_FIELD_PROPS: dict[str, tuple[str, ...]] = {
    "com.sun.star.text.textfield.User": ("NumberFormat", "IsShowFormula", "IsFixedLanguage"),
    "com.sun.star.text.textfield.GetReference": (
        "SourceName",
        "ReferenceFieldSource",
        "ReferenceFieldPart",
        "SequenceNumber",
        "ReferenceFieldFlags",
        "ReferenceFieldLanguage",
    ),
}


class FlatField(NamedTuple):
    """One User or GetReference field copied before an untracked clear."""

    offset: int
    shown: str
    content: str
    service: str
    props: tuple[tuple[str, Any], ...]
    master_name: str
    visible: bool
    char_props: tuple[tuple[str, Any], ...]


class FlatFieldSnap(NamedTuple):
    """Python snapshot of User and GetReference fields, safe to keep after the old text is cleared."""

    text: str
    fields: tuple[FlatField, ...]


class FlatRegionSnap(NamedTuple):
    """Untracked header or footer snapshot: top-level paragraphs, then each table cell."""

    body: FlatFieldSnap | None
    cells: tuple[tuple[int, str, FlatFieldSnap], ...]


def _snapshot_flat_fields_in_paragraphs(paragraphs: Sequence[Any]) -> FlatFieldSnap | None:
    """Copy User and GetReference fields in *paragraphs*. Live objects cannot be kept after a clear."""
    para_texts: list[str] = []
    fields: list[FlatField] = []
    base = 0
    for el in paragraphs:
        para_fields: list[tuple[int, Any, str]] = []
        joined, offsets, portions = paragraph_portion_map(
            el, field_text=True, fields_out=para_fields,
        )
        # The field's own TextRange has no Char* properties; the TextField portion does.
        portion_at = dict(zip(offsets, portions))
        for off, field, shown in para_fields:
            svc = _field_service(field)
            if svc not in _FLATTENED_FIELD_SERVICES or not shown:
                continue
            props = tuple((name, field.getPropertyValue(name)) for name in _FLAT_FIELD_PROPS[svc])
            master_name = ""
            visible = True
            if svc == "com.sun.star.text.textfield.User":
                master = field.getTextFieldMaster()
                master_name = str(master.getPropertyValue("Name"))
                visible = bool(field.getPropertyValue("IsVisible"))
            fields.append(FlatField(
                base + off,
                shown,
                str(field.getPresentation(True)),
                svc,
                props,
                master_name,
                visible,
                direct_char_values(portion_at[off]),
            ))
        para_texts.append(joined)
        base += len(joined) + 1
    if not fields:
        return None
    return FlatFieldSnap("\n".join(para_texts), tuple(fields))


def snapshot_flattened_fields(text_obj: Any) -> FlatRegionSnap | None:
    """Copy User and GetReference fields in *text_obj* and its table cells before an untracked clear.

    Live field objects cannot be kept: an untracked header clear disposes them. Each cell is
    snapshotted on its own text so offsets never cross a cell.
    """
    body_paras: list[Any] = []
    cells: list[tuple[int, str, FlatFieldSnap]] = []
    table_idx = 0
    for el in iter_elements(text_obj.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            for cell_name in el.getCellNames():
                snap = _snapshot_flat_fields_in_paragraphs(cell_paragraphs(el.getCellByName(cell_name)))
                if snap is not None:
                    cells.append((table_idx, cell_name, snap))
            table_idx += 1
            continue
        body_paras.append(el)
    body = _snapshot_flat_fields_in_paragraphs(body_paras)
    if body is None and not cells:
        return None
    return FlatRegionSnap(body, tuple(cells))


def _place_snapshot_field(
    model: Any, text_obj: Any, at_end: Any, snap: FlatField, expected: str,
) -> Callable[[], None] | None:
    """Insert a field rebuilt from *snap* at *at_end*."""
    created = model.createInstance(snap.service)
    if snap.master_name:
        created.attachTextFieldMaster(
            model.getTextFieldMasters().getByName("com.sun.star.text.fieldmaster.User." + snap.master_name)
        )
    for name, value in snap.props:
        created.setPropertyValue(name, value)
    imported_char = direct_char_values(at_end)
    text_obj.insertTextContent(at_end, created, False)
    if snap.service == "com.sun.star.text.textfield.User" and not snap.visible:
        created.setPropertyValue("IsVisible", False)
    # The new HTML's own formatting wins, and saved values fill in what it does not set.
    apply_char_values_to_field(
        text_obj,
        at_end,
        _saved_char_props_after_import(snap.char_props, imported_char),
    )
    if field_presentation(created) != expected:
        best_effort(
            lambda: model.getTextFields().refresh(),
            "restore_snapshot_flattened_fields: refresh failed",
        )
        if field_presentation(created) != expected:
            text_obj.removeTextContent(created)
            return None

    def _remove_copy() -> None:
        text_obj.removeTextContent(created)

    return _remove_copy


def restore_snapshot_flattened_fields(
    model: Any, text_obj: Any, old: FlatRegionSnap, tables: Sequence[Any],
) -> list[tuple[str, str]]:
    """Put snapshotted User and GetReference fields back; return ``(presentation, content)`` of each restore.

    *tables* is the region's tables in order when the table count is unchanged, otherwise empty.
    Cell fields are matched by table position and cell name.
    """
    restored: list[tuple[str, str]] = []
    if old.body is not None:
        restored.extend(
            (field.shown, field.content)
            for field in _restore_flat_fields_in_elems(
                model,
                text_obj,
                old.body.text,
                [(field.offset, field.shown, field) for field in old.body.fields],
                list(iter_elements(text_obj.createEnumeration())),
                lambda at_end, snap, expected: _place_snapshot_field(model, text_obj, at_end, snap, expected),
            )
        )
    for table_idx, cell_name, snap in old.cells:
        if table_idx >= len(tables) or cell_name not in tables[table_idx].getCellNames():
            continue
        cell = tables[table_idx].getCellByName(cell_name)

        def _place_cell(
            at_end: Any, field: Any, expected: str, dest: Any = cell,
        ) -> Callable[[], None] | None:
            return _place_snapshot_field(model, dest, at_end, field, expected)

        restored.extend(
            (field.shown, field.content)
            for field in _restore_flat_fields_in_elems(
                model,
                cell,
                snap.text,
                [(field.offset, field.shown, field) for field in snap.fields],
                cell_paragraphs(cell),
                _place_cell,
            )
        )
    return restored
