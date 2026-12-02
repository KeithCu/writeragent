# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write identity helper for Writer UNO tests.

Two entry points:
- ``assert_roundtrip(ctx, doc, op="full")`` snapshots *doc*, runs the read-then-write cycle(s)
  for *op* (``"full"``, ``"search"``, ``"edit3"``, ``"range"``, ``"plain"``, ``"paragraph"``,
  ``"list"``, or ``"span"``), and asserts the snapshot is unchanged (or changed only in the
  edited paragraph's text for ``"edit3"`` and ``"plain"``). Returns the number of write-backs run.
- ``@roundtrip`` decorates a ``@with_native_doc("writer")`` test to run ``assert_roundtrip`` on the
  document's final state.

Normalisations (and nothing else):
- ``ListId`` is mapped to its order-of-first-appearance ordinal because write-backs generate new ids.
- Autostyle names (``P1``, ``T1``) are omitted, and automatic numbering style names not present in
  the document's ``NumberingStyles`` family (other than ``"Outline"``) are normalised to ``"<auto>"``.
- ``SoftPageBreak`` portions are skipped because they depend on layout.
- ``uno.Enum`` values are compared by ``.value``; UNO structs are flattened to tuples; ``NaN`` is
  normalised so equal ``NaN`` cell values compare equal.
- Regenerated annotation ``Name``/``ParentName`` ids are omitted in favour of ``bool(ParentName)``.
- Collection order of draw-page shapes, frames, graphics, embedded objects, comments and fields is
  sorted so object recreation order does not cause spurious diffs.
- Direct-vs-inherited property state is excluded by default so restatement does not fail the main
  check; pass ``include_direct=True`` to include ``(value, is_direct)`` pairs.
"""

from __future__ import annotations

import copy
import functools
import html as html_mod
import math
import re
from collections.abc import Callable
from typing import Any, Literal

import uno

from plugin.app import get_tools
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import TestingFactory, pinned_writer_tool_context
from tests.writer.doc_builders import body_elements, body_paragraphs

RoundTripOp = Literal["full", "search", "edit3", "range", "plain", "paragraph", "list", "span"]


class RoundtripMismatchError(AssertionError):
    """Raised when a read-then-write cycle changes the document snapshot or fails unexpectedly."""


_CHAR_BASIC = (
    "CharWeight",
    "CharPosture",
    "CharUnderline",
    "CharStrikeout",
    "CharEscapement",
    "CharHeight",
    "CharFontName",
    "CharColor",
    "CharBackColor",
    "CharStyleName",
    "HyperLinkURL",
)
_CHAR = (
    "CharStyleName",
    "CharWeight",
    "CharPosture",
    "CharUnderline",
    "CharUnderlineColor",
    "CharUnderlineHasColor",
    "CharWordMode",
    "CharStrikeout",
    "CharColor",
    "CharBackColor",
    "CharHighlight",
    "CharFontName",
    "CharHeight",
    "CharFontNameAsian",
    "CharHeightAsian",
    "CharWeightAsian",
    "CharPostureAsian",
    "CharFontNameComplex",
    "CharHeightComplex",
    "CharWeightComplex",
    "CharPostureComplex",
    "CharLocale",
    "CharLocaleAsian",
    "CharLocaleComplex",
    "HyperLinkURL",
    "CharEscapement",
    "CharEscapementHeight",
    "CharCaseMap",
    "CharKerning",
    "CharHidden",
    "CharEmphasis",
)
_PARA_BASIC = (
    "ParaStyleName",
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
    "NumberingStyleName",
    "NumberingLevel",
    "ListLabelString",
    "NumberingIsNumber",
    "ParaIsNumberingRestart",
)
_PARA_BASIC_BATCH = _PARA_BASIC + ("ListId",)
_PARA_PLAIN = (
    "ParaStyleName",
    "OutlineLevel",
    "NumberingStyleName",
    "NumberingLevel",
    "ListLabelString",
    "NumberingIsNumber",
    "ParaIsNumberingRestart",
    "NumberingStartValue",
)
_PARA_STATEFUL = (
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
    "PageDescName",
    "BreakType",
    "PageNumberOffset",
    "ParaTabStops",
    "ParaLineSpacing",
    "ParaKeepTogether",
    "ParaSplit",
    "ParaOrphans",
    "ParaWidows",
    "ParaBackColor",
    "WritingMode",
    "SnapToGrid",
)
_PARA_BATCH = _PARA_PLAIN + _PARA_STATEFUL + ("ListId",)
_TABLE_PROPS = (
    "RepeatHeadline",
    "HeaderRowCount",
    "TableTemplateName",
    "Width",
    "HoriOrient",
    "RelativeWidth",
    "IsWidthRelative",
    "BreakType",
    "PageDescName",
    "WritingMode",
)
_CELL_PROPS = ("BackColor", "VertOrient", "NumberFormat")
_CELL_BORDERS = ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
_FIELD_KEY_PROPS = ("IsFixed", "IsDate", "SourceName", "ReferenceFieldPart", "NumberingType", "Offset", "Name")
_RUBY_PROPS = ("RubyText", "RubyIsAbove", "RubyAdjust", "RubyCharStyleName", "RubyPosition")
_TABLE = "com.sun.star.text.TextTable"
_PDIV = "<!--Next 'div' was a 'text:p'.-->"
_TAG_RE = re.compile(r"<!--.*?-->|<(/?)([A-Za-z][A-Za-z0-9]*)\b[^>]*?(/?)>", re.S)
_VOID_TAGS = frozenset({"img", "br", "hr", "col", "meta", "input"})
_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_ASCII_FOLD = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u2013": "-", "\u2014": "-", "\t": " "})


def _plain(value: Any) -> Any:
    if isinstance(value, uno.Enum):
        return value.value
    if isinstance(value, float) and math.isnan(value):
        return "<nan>"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (tuple, list)):
        return tuple(_plain(v) for v in value)
    for names in (
        ("Language", "Country", "Variant"),
        ("Position", "Alignment", "FillChar"),
        ("Mode", "Height"),
        ("Color", "InnerLineWidth", "OuterLineWidth", "LineDistance", "LineStyle", "LineWidth"),
    ):
        if all(hasattr(value, n) for n in names):
            return tuple(_plain(getattr(value, n)) for n in names)
    return repr(value)[:80]


def _get(obj: Any, name: str) -> Any:
    try:
        return _plain(obj.getPropertyValue(name))
    except Exception:
        return None


def _batch_tolerant(obj: Any, names: tuple[str, ...]) -> list[tuple[Any, bool]]:
    """Fetch *names* in one tolerant UNO call, returning ``(plain_value, is_direct)`` pairs."""
    results = obj.getPropertyValuesTolerant(names)
    out: list[tuple[Any, bool]] = []
    for res in results:
        if res.Result == 0:
            out.append((_plain(res.Value), res.State.value == "DIRECT_VALUE"))
        else:
            out.append((None, False))
    return out


def _border_line(line: Any) -> tuple[Any, ...]:
    return (
        line.Color,
        line.InnerLineWidth,
        line.OuterLineWidth,
        line.LineDistance,
        getattr(line, "LineStyle", None),
        getattr(line, "LineWidth", None),
    )


def _table_border(table: Any) -> tuple[Any, ...] | None:
    try:
        tb = table.getPropertyValue("TableBorder2")
    except Exception:
        return None
    if tb is None:
        return None
    sides = tuple((n, _border_line(getattr(tb, n))) for n in ("TopLine", "BottomLine", "LeftLine", "RightLine", "HorizontalLine", "VerticalLine"))
    return sides + (("Distance", tb.Distance),)


def _object(obj: Any) -> tuple[Any, ...]:
    if obj.supportsService("com.sun.star.text.TextFrame"):
        kind, text = "frame", obj.getText().getString()
    elif obj.supportsService("com.sun.star.text.TextGraphicObject"):
        kind, text = "graphic", ""
    elif obj.supportsService("com.sun.star.text.TextEmbeddedObject"):
        kind, text = "ole", str(_get(obj, "CLSID") or "")
    else:
        return ("shape", obj.getName(), _get(obj, "AnchorType"))
    size = obj.getSize()
    return (kind, obj.getName(), _get(obj, "AnchorType"), size.Width, size.Height, text)


def _contents(range_: Any) -> list[tuple[Any, ...]]:
    found: list[tuple[Any, ...]] = []
    contents = range_.createContentEnumeration("com.sun.star.text.TextContent")
    while enum_has_more(contents):
        found.append(_object(contents.nextElement()))
    return found


def _field_services(field: Any) -> tuple[str, ...]:
    return tuple(
        s.rsplit(".", 1)[-1]
        for s in field.getSupportedServiceNames()
        if "textfield" in s.lower() and not s.endswith(".TextField")
    )


def _paragraph(
    para: Any,
    lists: dict[str, int],
    named_lists: frozenset[str],
    include_direct: bool,
    wide: bool,
) -> dict[str, Any]:
    runs: list[tuple[Any, ...]] = []
    open_ruby: list[Any] | None = None
    char_props = _CHAR if wide else _CHAR_BASIC
    portions = para.createEnumeration()
    while enum_has_more(portions):
        portion = portions.nextElement()
        kind = portion.getPropertyValue("TextPortionType")
        if kind == "SoftPageBreak":
            continue
        if wide and kind == "Ruby":
            if open_ruby is None:
                vals = [v for v, _d in _batch_tolerant(portion, _RUBY_PROPS)]
                open_ruby = ["Ruby", *vals, ""]
            else:
                runs.append(tuple(open_ruby))
                open_ruby = None
        elif kind == "Frame":
            runs.extend(("object", *obj) for obj in _contents(portion))
        elif wide and kind == "Footnote":
            note = portion.getPropertyValue("Footnote")
            runs.append(("Footnote", note.getAnchor().getString(), note.getText().getString()))
        elif wide and kind == "TextField":
            field = portion.getPropertyValue("TextField")
            runs.append(("TextField", _field_services(field), field.getPresentation(False)))
        elif wide and kind == "Annotation":
            field = portion.getPropertyValue("TextField")
            runs.append(("Annotation", _get(field, "Author"), _get(field, "Content"), bool(_get(field, "ParentName"))))
        elif kind != "Text":
            if wide:
                runs.append((kind, portion.getString(), _get(portion, "IsStart"), _get(portion, "IsCollapsed")))
            else:
                runs.append((kind,))
        elif portion.getString():
            text = portion.getString()
            if open_ruby is not None:
                open_ruby[-1] += text
            look = tuple(v for v, _d in _batch_tolerant(portion, char_props))
            if runs and runs[-1][:2] == ("text", look):
                runs[-1] = ("text", look, runs[-1][2] + text)
            else:
                runs.append(("text", look, text))

    if not wide:
        batch = _batch_tolerant(para, _PARA_BASIC_BATCH)
        out: dict[str, Any] = {"text": para.getString()}
        for name, (val, _direct) in zip(_PARA_BASIC, batch[: len(_PARA_BASIC)]):
            out[name] = val
        list_id = batch[len(_PARA_BASIC)][0]
        out["list"] = lists.setdefault(list_id, len(lists)) if list_id else None
        out["runs"] = runs
        out["anchored"] = _contents(para)
        return out

    batch = _batch_tolerant(para, _PARA_BATCH)
    plain_count = len(_PARA_PLAIN)
    stateful_end = plain_count + len(_PARA_STATEFUL)

    out = {"text": para.getString()}
    for name, (val, _direct) in zip(_PARA_PLAIN, batch[:plain_count]):
        if name == "NumberingStyleName" and val and val != "Outline" and val not in named_lists:
            val = "<auto>"
        out[name] = val
    for name, (val, is_direct) in zip(_PARA_STATEFUL, batch[plain_count:stateful_end]):
        out[name] = (val, is_direct) if include_direct else val

    list_id = batch[stateful_end][0]
    sec_raw = para.getPropertyValue("TextSection")
    out["section"] = sec_raw.getName() if sec_raw is not None else None
    out["list"] = lists.setdefault(list_id, len(lists)) if list_id else None
    out["runs"] = runs
    out["anchored"] = _contents(para)
    return out


def _table(
    table: Any,
    lists: dict[str, int],
    named_lists: frozenset[str],
    include_direct: bool,
    wide: bool,
) -> dict[str, Any]:
    if not wide:
        return {"table": [(name, table.getCellByName(name).getString()) for name in table.getCellNames()]}
    cell_names = tuple(table.getCellNames())
    cells: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    for name in cell_names:
        cell = table.getCellByName(name)
        cprops: dict[str, Any] = {p: _get(cell, p) for p in _CELL_PROPS}
        for bname in _CELL_BORDERS:
            bval = cell.getPropertyValue(bname)
            cprops[bname] = _border_line(bval) if bval is not None else None
        cprops["formula"] = cell.getFormula()
        cprops["value"] = _plain(cell.getValue())
        cprops["ctype"] = cell.getType().value
        cells.append((name, cprops, _elements(cell, lists, named_lists, include_direct, wide)))
    seps_raw = table.getPropertyValue("TableColumnSeparators") or ()
    out: dict[str, Any] = {
        "table": table.getName(),
        "rows": table.getRows().getCount(),
        "cols": table.getColumns().getCount(),
        "cell_names": cell_names,
        **{p: _get(table, p) for p in _TABLE_PROPS},
        "TableColumnSeparators": tuple((s.Position, s.IsVisible) for s in seps_raw),
        "TableBorder2": _table_border(table),
        "cells": cells,
    }
    return out


def _elements(
    text: Any,
    lists: dict[str, int],
    named_lists: frozenset[str],
    include_direct: bool,
    wide: bool = True,
) -> list[dict[str, Any]]:
    body: list[dict[str, Any]] = []
    for item in body_elements(text):
        if item.supportsService(_TABLE):
            body.append(_table(item, lists, named_lists, include_direct, wide))
        else:
            body.append(_paragraph(item, lists, named_lists, include_direct, wide))
    return body


def _is_range_anchor(anchor: Any) -> bool:
    if anchor.getString():
        return True
    try:
        return not anchor.getText().createTextCursorByRange(anchor).isCollapsed()
    except Exception:
        return False


def _page_regions(
    doc: Any,
    body: list[dict[str, Any]],
    first_page_style: Any,
    lists: dict[str, int],
    named_lists: frozenset[str],
    include_direct: bool,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    styles = doc.getStyleFamilies().getByName("PageStyles")
    queue: list[str] = []
    if isinstance(first_page_style, str) and first_page_style:
        queue.append(first_page_style)
    for item in body:
        pdesc = item.get("PageDescName")
        if isinstance(pdesc, tuple):
            pdesc = pdesc[0]
        if isinstance(pdesc, str) and pdesc:
            queue.append(pdesc)
    seen: set[str] = set()
    while queue:
        style_name = queue.pop(0)
        if style_name in seen or not styles.hasByName(style_name):
            continue
        seen.add(style_name)
        style = styles.getByName(style_name)
        follow = _get(style, "FollowStyle")
        if isinstance(follow, str) and follow and follow not in seen:
            queue.append(follow)
        for on, props in (
            ("HeaderIsOn", ("HeaderText", "HeaderTextFirst", "HeaderTextLeft")),
            ("FooterIsOn", ("FooterText", "FooterTextFirst", "FooterTextLeft")),
        ):
            if _get(style, on) is not True:
                continue
            for prop in props:
                region = style.getPropertyValue(prop)
                if region is not None:
                    out[f"{style_name}/{prop}"] = _elements(region, lists, named_lists, include_direct, True)
    return out


def snapshot(doc: Any, *, include_direct: bool = False, wide: bool = True) -> dict[str, Any]:
    """Return a normalised structural snapshot of *doc*.

    When *include_direct* is ``True``, stateful paragraph properties are recorded as
    ``(value, is_direct)`` pairs so restatement between style and direct formatting is detected.
    Pass ``wide=False`` for the lightweight body-only snapshot used by ``@roundtrip`` on existing
    feature tests outside the identity suite.
    """
    lists: dict[str, int] = {}
    if not wide:
        return {"body": _elements(doc.getText(), lists, frozenset(), False, False), "redlines": doc.getRedlines().getCount()}
    named_lists = frozenset(doc.getStyleFamilies().getByName("NumberingStyles").getElementNames())
    body = _elements(doc.getText(), lists, named_lists, include_direct, True)

    notes: list[tuple[str, str, list[dict[str, Any]]]] = []
    for kind, getter in (("Footnotes", "getFootnotes"), ("Endnotes", "getEndnotes")):
        coll = getattr(doc, getter)()
        for idx in range(coll.getCount()):
            note = coll.getByIndex(idx)
            notes.append((kind, note.getLabel(), _elements(note.getText(), lists, named_lists, include_direct)))

    bookmarks: dict[str, tuple[bool, str]] = {}
    bm_coll = doc.getBookmarks()
    for name in bm_coll.getElementNames():
        anchor = bm_coll.getByName(name).getAnchor()
        bookmarks[name] = (_is_range_anchor(anchor), anchor.getString())

    sections: dict[str, tuple[Any, Any, int]] = {}
    sec_coll = doc.getTextSections()
    for name in sec_coll.getElementNames():
        sec = sec_coll.getByName(name)
        cols = sec.getPropertyValue("TextColumns")
        col_count = cols.getColumnCount() if cols is not None else 0
        sections[name] = (_get(sec, "IsVisible"), _get(sec, "IsProtected"), col_count)

    frames: list[tuple[str, Any, list[dict[str, Any]]]] = []
    frame_coll = doc.getTextFrames()
    for name in sorted(frame_coll.getElementNames()):
        frame = frame_coll.getByName(name)
        frames.append((name, _get(frame, "AnchorType"), _elements(frame.getText(), lists, named_lists, include_direct)))

    graphics: list[tuple[str, Any, int, int]] = []
    gfx_coll = doc.getGraphicObjects()
    for name in sorted(gfx_coll.getElementNames()):
        g = gfx_coll.getByName(name)
        size = g.getSize()
        graphics.append((name, _get(g, "AnchorType"), size.Width, size.Height))

    embedded: list[tuple[str, Any, Any]] = []
    emb_coll = doc.getEmbeddedObjects()
    for name in sorted(emb_coll.getElementNames()):
        e = emb_coll.getByName(name)
        embedded.append((name, _get(e, "AnchorType"), _get(e, "CLSID")))

    page = doc.getDrawPage()
    shapes_list: list[tuple[str, Any, str]] = []
    for idx in range(page.getCount()):
        shp = page.getByIndex(idx)
        shp_type = shp.getShapeType()
        shp_text = shp.getString() if hasattr(shp, "getString") else ""
        shapes_list.append((shp_type, _get(shp, "AnchorType"), shp_text))
    shapes = tuple(sorted(shapes_list, key=repr))

    idx_coll = doc.getDocumentIndexes()
    indexes = tuple((idx_coll.getByIndex(i).getName(), idx_coll.getByIndex(i).getServiceName()) for i in range(idx_coll.getCount()))

    fields: list[tuple[tuple[str, ...], str, tuple[tuple[str, Any], ...]]] = []
    comments: list[tuple[Any, Any, bool, str, bool]] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        services = _field_services(fld)
        if "Annotation" in services:
            anchor = fld.getAnchor()
            comments.append((
                _get(fld, "Author"),
                _get(fld, "Content"),
                bool(_get(fld, "ParentName")),
                anchor.getString(),
                _is_range_anchor(anchor),
            ))
        else:
            kprops = tuple((p, v) for p in _FIELD_KEY_PROPS if (v := _get(fld, p)) is not None)
            fields.append((services, fld.getPresentation(False), kprops))

    cur = doc.getText().createTextCursor()
    first_page_style = _get(cur, "PageStyleName")

    return {
        "body": body,
        "notes": notes,
        "bookmarks": bookmarks,
        "sections": sections,
        "frames": frames,
        "graphics": graphics,
        "embedded": embedded,
        "shapes": shapes,
        "indexes": indexes,
        "fields": sorted(fields, key=repr),
        "comments": sorted(comments, key=repr),
        "first_page_style": first_page_style,
        "page_regions": _page_regions(doc, body, first_page_style, lists, named_lists, include_direct),
        "redlines": doc.getRedlines().getCount(),
    }


def _walk(a: Any, b: Any, path: str, out: list[str]) -> None:
    if a == b:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in list(a) + [k for k in b if k not in a]:
            _walk(a.get(key, "<absent>"), b.get(key, "<absent>"), f"{path}.{key}" if path else str(key), out)
        return
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and type(a) is type(b):
        if len(a) != len(b):
            brief_a = [e.get("text", e.get("table")) if isinstance(e, dict) else e for e in a]
            brief_b = [e.get("text", e.get("table")) if isinstance(e, dict) else e for e in b]
            out.append(f"{path}: length {len(a)} -> {len(b)} ({brief_a!r} -> {brief_b!r})")
            return
        for idx, (x, y) in enumerate(zip(a, b)):
            _walk(x, y, f"{path}[{idx}]", out)
        return
    out.append(f"{path}: {a!r} -> {b!r}")


def _differences(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    _walk(before, after, "", diffs)
    return diffs


def _text_only(para: Any) -> str:
    """Join only ``Text`` portions of *para* (omitting footnote labels, fields and comment anchors)."""
    out: list[str] = []
    portions = para.createEnumeration()
    while enum_has_more(portions):
        portion = portions.nextElement()
        if portion.getPropertyValue("TextPortionType") == "Text":
            out.append(portion.getString())
    return "".join(out)


def _content_str(content: Any) -> str:
    return "\n".join(content) if isinstance(content, list) else str(content or "")


def _parse_elements(html: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    stack: list[int] = []
    for m in _TAG_RE.finditer(html):
        if m.group(0).startswith("<!--"):
            continue
        close, tag, selfclose = m.group(1), m.group(2).lower(), m.group(3)
        if close:
            while stack:
                idx = stack.pop()
                out[idx]["end"] = m.end()
                if out[idx]["tag"] == tag:
                    break
            continue
        out.append({"tag": tag, "start": m.start(), "end": m.end(), "open": m.group(0), "depth": len(stack), "parent": stack[-1] if stack else None})
        if not selfclose and tag not in _VOID_TAGS:
            stack.append(len(out) - 1)
    return out


def _block_span_for(
    html: str, needle: str, *, search_from: int = 0, search_to: int | None = None
) -> tuple[int, int, str] | None:
    """Return ``(start, end, block_html)`` for the outermost block holding *needle* (wrapping ``<li>`` in its list tag)."""
    hi = len(html) if search_to is None else search_to
    els = _parse_elements(html)
    candidates = [
        e for e in els
        if e["start"] >= search_from and e["end"] <= hi
        and (e["tag"] == "p" or re.fullmatch(r"h[1-6]", e["tag"]) or (e["tag"] == "div" and "data-lo-style=" in e["open"]))
    ]
    norm_needle = needle.replace("\xa0", " ")
    chosen: dict[str, Any] | None = None
    pos = html.find(needle, search_from, hi)
    if pos < 0:
        pos = html.find(html_mod.escape(needle, quote=False), search_from, hi)
    if pos >= 0:
        holds = [e for e in candidates if e["start"] <= pos < e["end"]]
        if holds:
            chosen = min(holds, key=lambda x: x["depth"])
    if chosen is None:
        # Match against tag-stripped text (normalising nbsp) when inline markup splits *needle*.
        for el in candidates:
            plain = html_mod.unescape(re.sub(r"<[^>]+>", "", html[el["start"]:el["end"]])).replace("\xa0", " ")
            if norm_needle in plain:
                chosen = el
                break
    if chosen is None and len(norm_needle.strip()) >= 8:
        # Fallback when an inline annotation/footnote body sits inside the paragraph text.
        stripped = norm_needle.strip()
        head, tail = stripped[:5], stripped[-5:]
        for el in candidates:
            plain = html_mod.unescape(re.sub(r"<[^>]+>", "", html[el["start"]:el["end"]])).replace("\xa0", " ")
            hpos = plain.find(head)
            if hpos >= 0 and plain.find(tail, hpos + len(head)) >= 0:
                chosen = el
                break
    if chosen is None:
        return None
    parent = els[chosen["parent"]] if chosen["parent"] is not None else None
    if parent is not None and parent["tag"] == "li" and parent["parent"] is not None:
        lst = els[parent["parent"]]
        wrapped = f"{lst['open']}{html[parent['start']:parent['end']]}</{lst['tag']}>"
        return parent["start"], parent["end"], wrapped
    start = chosen["start"]
    lead = html[:start].rstrip()
    if lead.endswith(_PDIV):
        start = len(lead) - len(_PDIV)
    return start, chosen["end"], html[start:chosen["end"]]


def _replace_in_html_text(fragment: str, old: str, new: str) -> str | None:
    """Replace the first occurrence of *old* with *new* in HTML text nodes only (never inside tags/attributes)."""
    parts = re.split(r"(<[^>]+>)", fragment)
    for idx in range(0, len(parts), 2):
        if old in parts[idx]:
            parts[idx] = parts[idx].replace(old, new, 1)
            return "".join(parts)
    return None


def _balance_list_slice(raw_slice: str, first_block: str, last_block: str) -> str:
    """Wrap unmatched leading/trailing ``<li>`` items in their list tag when a multi-block slice crosses a list."""
    out = raw_slice
    if out.lstrip().startswith("<li") and not out.lstrip().startswith(("<ol", "<ul")):
        open_tag = first_block[: first_block.index(">") + 1]
        out = open_tag + out
    if out.rstrip().endswith("</li>"):
        tag = "ul" if last_block.lstrip().startswith("<ul") else "ol"
        out = f"{out}</{tag}>"
    return out


def _select(doc: Any, first: int, last: int, inset: int = 0) -> None:
    text = doc.getText()
    elements = body_elements(text)
    cursor = text.createTextCursorByRange(elements[first].getStart())
    cursor.goRight(inset, False)
    end = text.createTextCursorByRange(elements[last].getEnd())
    end.goLeft(inset, False)
    cursor.gotoRange(end.getStart(), True)
    doc.getCurrentController().select(cursor)


def _body_para_indices(before: dict[str, Any]) -> list[int]:
    return [i for i, e in enumerate(before["body"]) if "table" not in e and e["text"]]


def _pick_host_index(before: dict[str, Any], host: str | None) -> int | None:
    paras = _body_para_indices(before)
    if not paras:
        return None
    if host is not None:
        for i in paras:
            if host in before["body"][i]["text"]:
                return i
        return None
    return paras[len(paras) // 2]


def _pick_word(text: str, all_texts: list[str], edit_word: tuple[str, str] | None) -> tuple[str, str] | None:
    if edit_word is not None:
        return edit_word if edit_word[0] in text else None
    for m in _WORD_RE.finditer(text):
        word = m.group(0)
        if sum(t.count(word) for t in all_texts) == 1:
            # Change word length by +1 so character-step replace offset bugs before objects trigger.
            return word, word + "x"
    return None


def _with_para_text_edit(snap: dict[str, Any], body_idx: int, old: str, new: str) -> dict[str, Any]:
    """Return a copy of *snap* with *old* replaced by *new* only in body paragraph *body_idx*."""
    expected = copy.deepcopy(snap)
    para = expected["body"][body_idx]
    para["text"] = para["text"].replace(old, new, 1)
    replaced = False
    new_runs: list[tuple[Any, ...]] = []
    for run in para["runs"]:
        if not replaced and run[0] == "text" and old in run[2]:
            new_runs.append((run[0], run[1], run[2].replace(old, new, 1)))
            replaced = True
        else:
            new_runs.append(run)
    para["runs"] = new_runs
    return expected


def _search_write(ctx: Any, doc: Any, para: Any, content: Any) -> dict[str, Any]:
    shown = para.getString()
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "search", "old_content": shown, "content": content}, doc_type="writer"
    )
    if wrote.get("code") == "OLD_CONTENT_NOT_FOUND":
        plain = _text_only(para)
        if plain and plain != shown:
            wrote = TestingFactory.execute_tool(
                doc, ctx, "apply_content", {"target": "search", "old_content": plain, "content": content}, doc_type="writer"
            )
    return wrote


def _para_offsets(ctx: Any, doc: Any, target_idx: int) -> tuple[int, int] | None:
    elements = body_elements(doc.getText())
    target_text = elements[target_idx].getString()
    res = TestingFactory.execute_tool(
        doc, ctx, "search", {"pattern": target_text, "return_offsets": True}, doc_type="writer"
    )
    for match in res.get("ranges") or []:
        if "start" in match and "end" in match:
            return int(match["start"]), int(match["end"])
    pos = 0
    for idx, el in enumerate(elements):
        if el.supportsService(_TABLE):
            return None
        s = el.getString()
        if idx == target_idx:
            return pos, pos + len(s)
        pos += len(s) + 1
    return None


def _ranges(op: RoundTripOp, before: dict[str, Any], host: str | None) -> list[tuple[int, int, int]]:
    body = before["body"]
    paras = _body_para_indices(before)
    if op == "paragraph":
        if host is not None:
            idx = _pick_host_index(before, host)
            return [(idx, idx, 0)] if idx is not None else []
        return [(i, i, 0) for i in paras]
    if op == "list":
        groups: dict[int, list[int]] = {}
        for i in paras:
            # Skip chapter Outline numbering; it is controlled by heading levels rather than a list block.
            if body[i]["list"] is not None and body[i]["NumberingStyleName"] != "Outline":
                groups.setdefault(body[i]["list"], []).append(i)
        return [(g[0], g[-1], 0) for g in groups.values()]
    return [(paras[0], paras[-1], 1)] if len(paras) > 1 else []


def _require_ok(op: RoundTripOp, stage: str, result: dict[str, Any]) -> None:
    if result.get("status") != "ok":
        raise RoundtripMismatchError(f"{op} {stage} failed: {result}")


def _check_diff(op: RoundTripOp, label: str, expected: dict[str, Any], actual: dict[str, Any], html: str = "") -> None:
    changed = _differences(expected, actual)
    if changed:
        tail = f"\nread: {html[:600]}" if html else ""
        raise RoundtripMismatchError(f"{op} write-back of {label} changed it:\n" + "\n".join(changed[:30]) + tail)


def _run_full(ctx: Any, doc: Any, before: dict[str, Any], include_direct: bool, wide: bool) -> int:
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
    _require_ok("full", "read", read)
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read["content"]}, doc_type="writer"
    )
    _require_ok("full", "write", wrote)
    _check_diff("full", "the document", before, snapshot(doc, include_direct=include_direct, wide=wide), _content_str(read.get("content")))
    return 1


def _run_search(ctx: Any, doc: Any, before: dict[str, Any], host: str | None, include_direct: bool) -> int:
    idx = _pick_host_index(before, host)
    if idx is None:
        return 0
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
    _require_ok("search", "read", read)
    html = _content_str(read.get("content"))
    para = body_elements(doc.getText())[idx]
    needle = host if host is not None else (para.getString() or _text_only(para))
    span = _block_span_for(html, needle)
    if span is None:
        raise RoundtripMismatchError(f"search could not locate block for {needle!r} in read:\n{html[:600]}")
    wrote = _search_write(ctx, doc, para, span[2])
    _require_ok("search", "write", wrote)
    _check_diff("search", f"block[{idx}]", before, snapshot(doc, include_direct=include_direct), span[2])
    return 1


def _run_edit3(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    host: str | None,
    edit_word: tuple[str, str] | None,
    include_direct: bool,
) -> int:
    idx = _pick_host_index(before, host)
    body = before["body"]
    if idx is None or idx == 0 or idx + 1 >= len(body):
        return 0
    if any("table" in body[k] or not body[k]["text"] for k in (idx - 1, idx, idx + 1)):
        return 0
    all_texts = [e["text"] for e in body if "table" not in e]
    pair = _pick_word(body[idx]["text"], all_texts, edit_word)
    if pair is None:
        return 0
    old_word, new_word = pair

    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
    _require_ok("edit3", "read", read)
    html = _content_str(read.get("content"))
    elements = body_elements(doc.getText())
    p_first, p_mid, p_last = elements[idx - 1], elements[idx], elements[idx + 1]
    s_mid = _block_span_for(html, host if host is not None else p_mid.getString())
    if s_mid is None:
        raise RoundtripMismatchError(f"edit3 could not locate middle block [{idx}] in read:\n{html[:600]}")
    s_first = _block_span_for(html, p_first.getString(), search_to=s_mid[0])
    if s_first is None and p_first.getString() in html[s_mid[0]:s_mid[1]]:
        # Unnumbered list continuation paragraphs share one <li> with the preceding item.
        s_first = s_mid
    s_last = _block_span_for(html, p_last.getString(), search_from=s_mid[1])
    if s_first is None or s_last is None or s_first[0] >= s_last[1]:
        raise RoundtripMismatchError(f"edit3 could not locate 3 blocks around [{idx}] in read:\n{html[:600]}")

    mid_orig = html[s_mid[0]:s_mid[1]]
    mid_edited = _replace_in_html_text(mid_orig, old_word, new_word)
    if mid_edited is None:
        raise RoundtripMismatchError(f"edit3 word {old_word!r} missing from middle block text:\n{mid_orig[:400]}")
    raw_edited = html[s_first[0]:s_mid[0]] + mid_edited + html[s_mid[1]:s_last[1]]
    edited_html = _balance_list_slice(raw_edited, s_first[2], s_last[2])

    wrote = TestingFactory.execute_tool(
        doc,
        ctx,
        "apply_content",
        {
            "target": "search",
            "start_anchor": p_first.getString(),
            "end_anchor": p_last.getString(),
            "content": edited_html,
        },
        doc_type="writer",
    )
    _require_ok("edit3", "write", wrote)
    after = snapshot(doc, include_direct=include_direct)
    expected = _with_para_text_edit(before, idx, old_word, new_word)
    _check_diff("edit3", f"blocks[{idx - 1}..{idx + 1}]", expected, after, edited_html)
    return 1


def _run_range(ctx: Any, doc: Any, before: dict[str, Any], host: str | None, include_direct: bool) -> int:
    idx = _pick_host_index(before, host)
    if idx is None:
        return 0
    span = _para_offsets(ctx, doc, idx)
    if span is None:
        return 0
    read = TestingFactory.execute_tool(
        doc, ctx, "get_content", {"scope": "range", "start": span[0], "end": span[1]}, doc_type="writer"
    )
    _require_ok("range", "read", read)
    para = body_elements(doc.getText())[idx]
    wrote = _search_write(ctx, doc, para, read["content"])
    _require_ok("range", "write", wrote)
    _check_diff("range", f"range[{span[0]}:{span[1]}]", before, snapshot(doc, include_direct=include_direct), _content_str(read.get("content")))
    return 1


def _run_plain(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    host: str | None,
    edit_word: tuple[str, str] | None,
    plain_sentence: tuple[str, str, str, str] | None,
    include_direct: bool,
) -> int:
    idx = _pick_host_index(before, host)
    if idx is None:
        return 0
    para_text = before["body"][idx]["text"]
    all_texts = [p.getString() for p in body_paragraphs(doc.getText())]
    pair = _pick_word(para_text, all_texts, edit_word)
    if pair is None and plain_sentence is None:
        return 0
    writes = 0
    cur_snap = before
    if pair is not None:
        old_word, new_word = pair
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "search", "old_content": old_word, "content": new_word}, doc_type="writer"
        )
        _require_ok("plain", "word write", wrote)
        expected = _with_para_text_edit(cur_snap, idx, old_word, new_word)
        cur_snap = snapshot(doc, include_direct=include_direct)
        _check_diff("plain", f"word {old_word!r}->{new_word!r}", expected, cur_snap)
        writes += 1

    # Sentence-level ASCII needle check: explicit pair or auto-derived when paragraph holds smart punctuation/tabs.
    sentence_spec = plain_sentence
    if sentence_spec is None:
        live_text = cur_snap["body"][idx]["text"]
        folded = live_text.translate(_ASCII_FOLD)
        if folded != live_text:
            live_all = [e["text"] for e in cur_snap["body"] if "table" not in e]
            spair = _pick_word(live_text, live_all, None)
            if spair is not None and spair[0] in folded:
                sentence_spec = (folded, folded.replace(spair[0], spair[1], 1), spair[0], spair[1])
    if sentence_spec is not None:
        ascii_old, ascii_new, doc_old, doc_new = sentence_spec
        sent_idx = next((i for i in _body_para_indices(cur_snap) if doc_old in cur_snap["body"][i]["text"]), idx)
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "search", "old_content": ascii_old, "content": ascii_new}, doc_type="writer"
        )
        _require_ok("plain", "sentence write", wrote)
        expected = _with_para_text_edit(cur_snap, sent_idx, doc_old, doc_new)
        after = snapshot(doc, include_direct=include_direct)
        _check_diff("plain", f"sentence {ascii_old!r}", expected, after)
        writes += 1
    return writes


def _run_selection(
    ctx: Any,
    doc: Any,
    op: RoundTripOp,
    before: dict[str, Any],
    host: str | None,
    include_direct: bool,
) -> int:
    targets = _ranges(op, before, host)
    for selected in targets:
        _select(doc, *selected)
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="selection")
        _require_ok(op, "read", read)
        wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=read["content"])
        _require_ok(op, "write", wrote)
        _check_diff(op, str(selected), before, snapshot(doc, include_direct=include_direct), _content_str(read.get("content")))
    return len(targets)


def assert_roundtrip(
    ctx: Any,
    doc: Any,
    op: RoundTripOp = "full",
    *,
    host: str | None = None,
    edit_word: tuple[str, str] | None = None,
    plain_sentence: tuple[str, str, str, str] | None = None,
    include_direct: bool = False,
    wide: bool = True,
) -> int:
    """Assert that read-then-write of *doc* under *op* preserves its structural snapshot."""
    before = snapshot(doc, include_direct=include_direct, wide=wide)
    if op == "full":
        return _run_full(ctx, doc, before, include_direct, wide)
    if op == "search":
        return _run_search(ctx, doc, before, host, include_direct)
    if op == "edit3":
        return _run_edit3(ctx, doc, before, host, edit_word, include_direct)
    if op == "range":
        return _run_range(ctx, doc, before, host, include_direct)
    if op == "plain":
        return _run_plain(ctx, doc, before, host, edit_word, plain_sentence, include_direct)
    return _run_selection(ctx, doc, op, before, host, include_direct)


def roundtrip(test: Callable[..., None]) -> Callable[[Any, Any], None]:
    """Decorator under ``@with_native_doc("writer")`` that asserts ``full`` round-trip after the test.

    Uses ``wide=False`` so existing feature tests outside ``test_roundtrip_uno.py`` keep their
    original body-level contract while full structural gaps remain tracked in ``XFAILS``.
    """

    @functools.wraps(test)
    def wrapper(ctx: Any, doc: Any) -> None:
        test(ctx=ctx, doc=doc)
        assert_roundtrip(ctx, doc, wide=False)

    return wrapper
