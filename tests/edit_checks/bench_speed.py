#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic Writer documents and speed benchmark for ``docs/tests/edit-check-speed.md``.

Builds a medium document (~350 paragraphs, 5 tables) and a big document (~2,300 paragraphs,
150 tables) as flat ODF (``.fodt``) without checking in real files, then measures the snapshot
and save/reopen timings of each speed-up idea on small (``basic_document``), medium, and big:

1. Baseline (current ``writer_snapshot`` and ``writer_save_snapshots`` over URP).
2. Inside LibreOffice (exact same code via ``com.sun.star.loader.Python`` ``XJob`` + ``AsyncCallback``).
3. From the file (``storeToURL`` as ``.fodt`` + ``xml.etree.ElementTree`` parse/canonicalize).
4. Styles filtering (``IsPhysical``-only styles vs all built-in styles).
5. Fewer UNO calls (batched/deduplicated ``fast_writer_snapshot`` with verified parity).

This file is loaded twice when running the in-process trial: by the external driver and as a
Python UNO component inside ``soffice`` (matching ``tests/writer/redlined_contract_bench.py``).
``fast_writer_snapshot`` is a temporary measurement prototype and should be deleted once Job 2
in ``docs/tests/edit-check-speed.md`` brings ``writer_snapshot`` down to its time.

Run standalone (using ``LO_PYTHON`` or ``.venv/bin/python`` when ``uno`` is available)::

    .venv/bin/python -m tests.edit_checks.bench_speed
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import logging
import os
import shutil
import statistics
import sys
import tempfile
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Literal, NamedTuple

import uno
import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.beans import NamedValue, PropertyValue
from com.sun.star.task import XJob

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

IMPL_NAME = "org.extension.writeragent.tests.EditCheckSpeedBench"
DocSize = Literal["small", "medium", "big"]
log = logging.getLogger(__name__)

# --- Synthetic flat ODF document builder ------------------------------------

_FODT_HEAD = """<?xml version="1.0" encoding="UTF-8"?>
<office:document
  xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
  xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
  xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
  xmlns:xlink="http://www.w3.org/1999/xlink"
  xmlns:dc="http://purl.org/dc/elements/1.1/"
  office:version="1.3"
  office:mimetype="application/vnd.oasis.opendocument.text">
<office:styles>
  <style:default-style style:family="paragraph">
    <style:text-properties fo:font-size="11pt" fo:language="en" fo:country="US"/>
  </style:default-style>
  <style:style style:name="Standard" style:family="paragraph" style:class="text"/>
  <style:style style:name="Text_20_body" style:display-name="Text body" style:family="paragraph" style:parent-style-name="Standard">
    <style:paragraph-properties fo:margin-bottom="0.21cm" fo:line-height="115%"/>
  </style:style>
  <style:style style:name="Heading_20_1" style:display-name="Heading 1" style:family="paragraph" style:parent-style-name="Standard" style:next-style-name="Text_20_body" style:default-outline-level="1">
    <style:text-properties fo:font-size="16pt" fo:font-weight="bold"/>
  </style:style>
  <style:style style:name="Heading_20_2" style:display-name="Heading 2" style:family="paragraph" style:parent-style-name="Standard" style:next-style-name="Text_20_body" style:default-outline-level="2">
    <style:text-properties fo:font-size="13pt" fo:font-weight="bold"/>
  </style:style>
  <text:list-style style:name="BenchBullets">
    <text:list-level-style-bullet text:level="1" text:bullet-char="•">
      <style:list-level-properties text:list-level-position-and-space-mode="label-alignment">
        <style:list-level-label-alignment text:label-followed-by="listtab" fo:text-indent="-0.6cm" fo:margin-left="1.2cm"/>
      </style:list-level-properties>
    </text:list-level-style-bullet>
  </text:list-style>
  <text:list-style style:name="BenchNumbers">
    <text:list-level-style-number text:level="1" style:num-suffix="." style:num-format="1">
      <style:list-level-properties text:list-level-position-and-space-mode="label-alignment">
        <style:list-level-label-alignment text:label-followed-by="listtab" fo:text-indent="-0.6cm" fo:margin-left="1.2cm"/>
      </style:list-level-properties>
    </text:list-level-style-number>
  </text:list-style>
</office:styles>
<office:automatic-styles>
  <style:style style:name="BoldSpan" style:family="text">
    <style:text-properties fo:font-weight="bold"/>
  </style:style>
  <style:style style:name="TblHeaderCell" style:family="table-cell">
    <style:table-cell-properties fo:background-color="#e8eef5" fo:border="0.5pt solid #888888" fo:padding="0.1cm"/>
  </style:style>
  <style:style style:name="TblBodyCell" style:family="table-cell">
    <style:table-cell-properties fo:border="0.5pt solid #cccccc" fo:padding="0.1cm"/>
  </style:style>
  <style:page-layout style:name="pm1">
    <style:page-layout-properties fo:page-width="21cm" fo:page-height="29.7cm" fo:margin-top="2.5cm" fo:margin-bottom="2.5cm" fo:margin-left="2.5cm" fo:margin-right="2.5cm"/>
    <style:header-style><style:header-footer-properties fo:min-height="0.6cm" fo:margin-bottom="0.4cm"/></style:header-style>
    <style:footer-style><style:header-footer-properties fo:min-height="0.6cm" fo:margin-top="0.4cm"/></style:footer-style>
  </style:page-layout>
</office:automatic-styles>
<office:master-styles>
  <style:master-page style:name="Standard" style:page-layout-name="pm1">
    <style:header><text:p text:style-name="Standard">Benchmark Document Header</text:p></style:header>
    <style:footer><text:p text:style-name="Standard">Benchmark Footer — Page <text:page-number text:select-page="current">1</text:page-number></text:p></style:footer>
  </style:master-page>
</office:master-styles>
<office:body><office:text>
"""

_FODT_TAIL = "</office:text></office:body></office:document>\n"

_PHRASES: tuple[str, ...] = (
    "The supplier delivers compliant equipment under the agreed schedule.",
    "Payment terms require settlement within thirty days of invoice receipt.",
    "Confidential information remains protected following agreement expiry.",
    "Quarterly verification checks confirm adherence to technical controls.",
    "Operational milestones track remediation items across all sites.",
)


class BenchSpec(NamedTuple):
    """Target counts for one synthetic benchmark document."""

    name: DocSize
    body_paragraphs: int
    tables: int
    table_rows: int
    table_cols: int
    bookmarks: int
    comments: int
    footnotes: int


MEDIUM_SPEC = BenchSpec(
    name="medium",
    body_paragraphs=292,
    tables=5,
    table_rows=4,
    table_cols=3,
    bookmarks=2,
    comments=2,
    footnotes=2,
)
# 292 body + (5*12 - 1*2 = 58) cell = 350 paragraphs, 5 tables.

BIG_SPEC = BenchSpec(
    name="big",
    body_paragraphs=560,
    tables=150,
    table_rows=4,
    table_cols=3,
    bookmarks=5,
    comments=5,
    footnotes=5,
)
# 560 body + (150*12 - 30*2 = 1740) cell = 2,300 paragraphs, 150 tables.


def _fodt_table(index: int, rows: int, cols: int, *, merge_header: bool) -> str:
    name = f"BenchTable{index:03d}"
    out = [
        f'<table:table table:name="{name}">',
        f'<table:table-column table:number-columns-repeated="{cols}"/>',
    ]
    for r in range(rows):
        out.append("<table:table-row>")
        if r == 0 and merge_header:
            out.append(
                f'<table:table-cell table:style-name="TblHeaderCell" office:value-type="string" '
                f'table:number-columns-spanned="{cols}">'
                f'<text:p text:style-name="Standard"><text:span text:style-name="BoldSpan">'
                f"Schedule {index} Summary</text:span></text:p></table:table-cell>"
            )
            out.append("<table:covered-table-cell/>" * (cols - 1))
        else:
            style = "TblHeaderCell" if r == 0 else "TblBodyCell"
            for c in range(cols):
                label = f"Col {c + 1}" if r == 0 else f"T{index} R{r}C{c} item"
                out.append(
                    f'<table:table-cell table:style-name="{style}" office:value-type="string">'
                    f'<text:p text:style-name="Standard">{label}</text:p></table:table-cell>'
                )
        out.append("</table:table-row>")
    out.append("</table:table>\n")
    return "".join(out)


def build_bench_fodt(spec: BenchSpec) -> str:
    """Build a synthetic Writer flat ODF XML string matching *spec*."""
    chunks: list[str] = [_FODT_HEAD]
    # Spread tables evenly across body paragraphs.
    table_interval = max(1, spec.body_paragraphs // max(spec.tables, 1))
    tables_emitted = 0
    bm_emitted = 0
    cm_emitted = 0
    fn_emitted = 0

    for p_idx in range(spec.body_paragraphs):
        if p_idx == 0:
            chunks.append(
                '<text:h text:style-name="Heading_20_1" text:outline-level="1">'
                f"Benchmark {spec.name.title()} Specification</text:h>\n"
            )
        elif p_idx == 1:
            # Unique target word for single-edit checks (matches REPLACE_WORD).
            chunks.append(
                '<text:p text:style-name="Text_20_body">'
                'The consortium delivers <text:span text:style-name="BoldSpan">zephyr</text:span> '
                "modules on schedule under this specification.</text:p>\n"
            )
        elif p_idx % 25 == 0:
            chunks.append(
                '<text:h text:style-name="Heading_20_2" text:outline-level="2">'
                f"Section {p_idx // 25}: Compliance Controls</text:h>\n"
            )
        elif p_idx % 25 in (10, 11):
            chunks.append(
                '<text:list text:style-name="BenchBullets"><text:list-item>'
                f'<text:p text:style-name="Standard">Bullet item {p_idx} confirming scope.</text:p>'
                "</text:list-item></text:list>\n"
            )
        elif p_idx % 25 in (12, 13):
            chunks.append(
                '<text:list text:style-name="BenchNumbers"><text:list-item>'
                f'<text:p text:style-name="Standard">Numbered phase {p_idx} milestone.</text:p>'
                "</text:list-item></text:list>\n"
            )
        else:
            phrase = _PHRASES[p_idx % len(_PHRASES)]
            extra = ""
            if bm_emitted < spec.bookmarks and p_idx >= 3 + bm_emitted * 7:
                bm_emitted += 1
                extra += (
                    f' <text:bookmark-start text:name="BenchBM{bm_emitted}"/>'
                    f'anchor{bm_emitted}<text:bookmark-end text:name="BenchBM{bm_emitted}"/>'
                )
            elif cm_emitted < spec.comments and p_idx >= 5 + cm_emitted * 9:
                cm_emitted += 1
                extra += (
                    f' <office:annotation office:name="BenchAnn{cm_emitted}">'
                    f"<dc:creator>Alice</dc:creator><dc:date>2026-01-02T03:04:05</dc:date>"
                    f"<text:p>Check clause {cm_emitted}</text:p></office:annotation>"
                    f'reviewed{cm_emitted}<office:annotation-end office:name="BenchAnn{cm_emitted}"/>'
                )
            elif fn_emitted < spec.footnotes and p_idx >= 7 + fn_emitted * 11:
                fn_emitted += 1
                extra += (
                    f'<text:note text:id="ftn{fn_emitted}" text:note-class="footnote">'
                    f"<text:note-citation>{fn_emitted}</text:note-citation>"
                    f'<text:note-body><text:p text:style-name="Standard">'
                    f"Footnote note {fn_emitted} detail.</text:p></text:note-body></text:note>"
                )
            elif p_idx % 17 == 0:
                extra += (
                    ' See <text:a xlink:type="simple" xlink:href="https://example.com/spec">'
                    "portal reference</text:a>."
                )
            chunks.append(
                f'<text:p text:style-name="Text_20_body">Clause {p_idx}: '
                f'<text:span text:style-name="BoldSpan">Key{p_idx}</text:span> {phrase}{extra}</text:p>\n'
            )

        if tables_emitted < spec.tables and (p_idx + 1) % table_interval == 0:
            tables_emitted += 1
            chunks.append(
                _fodt_table(
                    tables_emitted,
                    spec.table_rows,
                    spec.table_cols,
                    merge_header=(tables_emitted % 5 == 1),
                )
            )

    while tables_emitted < spec.tables:
        tables_emitted += 1
        chunks.append(
            _fodt_table(
                tables_emitted,
                spec.table_rows,
                spec.table_cols,
                merge_header=(tables_emitted % 5 == 1),
            )
        )

    chunks.append(_FODT_TAIL)
    return "".join(chunks)


# --- Trial helpers (FODT, physical styles, batched UNO snapshot) ------------

_NS_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_NS_STYLE = "{urn:oasis:names:tc:opendocument:xmlns:style:1.0}"
_NS_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_NS_META = "{urn:oasis:names:tc:opendocument:xmlns:meta:1.0}"
_NS_OFFICEOOO = "{http://openoffice.org/2009/office}"
_NOISE_ATTRS = frozenset(
    {
        f"{_NS_OFFICEOOO}rsid",
        f"{_NS_OFFICEOOO}paragraph-rsid",
        "{http://www.w3.org/XML/1998/namespace}id",
        f"{_NS_TEXT}id",
    }
)
_SKIP_SECTIONS = frozenset({f"{_NS_OFFICE}settings", f"{_NS_OFFICE}scripts", f"{_NS_OFFICE}font-face-decls"})


def fodt_canonical_digest(path: str) -> tuple[str, int]:
    """Parse flat ODF *path*, resolve automatic styles, strip known noise, and return ``(sha256, elem_count)``."""
    tree = ET.parse(path)
    root = tree.getroot()
    auto_styles: dict[str, tuple[tuple[str, Any], ...]] = {}
    auto_el = root.find(f"{_NS_OFFICE}automatic-styles")
    if auto_el is not None:
        for st in auto_el:
            name = st.attrib.get(f"{_NS_STYLE}name")
            if not name:
                continue
            props: list[tuple[str, Any]] = []
            for k, v in sorted(st.attrib.items()):
                if k not in (f"{_NS_STYLE}name",) and k not in _NOISE_ATTRS:
                    props.append((k, v))
            for child in st:
                c_attrs = tuple((k, v) for k, v in sorted(child.attrib.items()) if k not in _NOISE_ATTRS)
                props.append((child.tag, c_attrs))
            auto_styles[name] = tuple(props)

    h = hashlib.sha256()
    count = 0

    def walk(el: ET.Element) -> None:
        nonlocal count
        tag = el.tag
        if tag in _SKIP_SECTIONS or tag == f"{_NS_TEXT}soft-page-break":
            return
        if tag == f"{_NS_OFFICE}meta":
            # Keep user-defined metadata, title, subject, description, keywords; drop volatile timestamps/cycles.
            for child in el:
                if child.tag not in (
                    f"{_NS_META}editing-cycles",
                    f"{_NS_META}editing-duration",
                    f"{_NS_META}generator",
                ):
                    walk(child)
            return
        count += 1
        h.update(tag.encode())
        for k, v in sorted(el.attrib.items()):
            if k in _NOISE_ATTRS:
                continue
            if k.endswith("style-name") and v in auto_styles:
                h.update(f"{k}={auto_styles[v]!r}".encode())
            else:
                h.update(f"{k}={v}".encode())
        if el.text:
            h.update(el.text.encode())
        for child in el:
            walk(child)
            if child.tail:
                h.update(child.tail.encode())

    walk(root)
    return h.hexdigest()[:16], count


def measure_fodt_snapshot(doc: Any) -> dict[str, float | int | str]:
    """Time flat ODF ``storeToURL`` and local XML parse/canonicalization."""
    from plugin.framework.uno_context import create_property_value  # in-function: pythonloader activates before checkout purge

    fd, path = tempfile.mkstemp(suffix=".fodt")
    os.close(fd)
    try:
        url = uno.systemPathToFileUrl(path)
        t0 = time.perf_counter()
        doc.storeToURL(url, (create_property_value("FilterName", "OpenDocument Text Flat XML"),))
        t1 = time.perf_counter()
        digest, elem_count = fodt_canonical_digest(path)
        t2 = time.perf_counter()
        size_kb = os.path.getsize(path) / 1024.0
        return {
            "export_s": round(t1 - t0, 4),
            "parse_s": round(t2 - t1, 4),
            "total_s": round(t2 - t0, 4),
            "size_kb": round(size_kb, 1),
            "elements": elem_count,
            "digest": digest,
        }
    finally:
        if os.path.exists(path):
            os.unlink(path)


def _physical_styles_snapshot(fams: Any) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Snapshot only ``IsPhysical`` styles (plus ``CharacterStyles/Standard``) and return ``(styles, page_style_objs)``."""
    from tests.writer.roundtrip import (  # in-function: pythonloader activates before checkout purge
        _CHAR_STYLE_PROPS,
        _FRAME_STYLE_PROPS,
        _NUM_LEVEL_PROPS,
        _PARA_STYLE_PROPS,
        _page_style_snapshot,
        _plain,
    )

    out: dict[str, dict[str, Any]] = {}
    for fam_name, props in (
        ("ParagraphStyles", _PARA_STYLE_PROPS),
        ("CharacterStyles", _CHAR_STYLE_PROPS),
        ("FrameStyles", _FRAME_STYLE_PROPS),
    ):
        fam = fams.getByName(fam_name)
        fam_out: dict[str, Any] = {}
        for name in sorted(fam.getElementNames()):
            st = fam.getByName(name)
            # SwXStyle::GetStyleProperty<FN_UNO_IS_PHYSICAL> reports False for CharacterStyles/Standard even after edits.
            if not st.getPropertyValue("IsPhysical") and not (fam_name == "CharacterStyles" and name == "Standard"):
                fam_out[name] = None
                continue
            vals = st.getPropertyValues(props)
            entry = {p: _plain(v) for p, v in zip(props, vals)}
            if isinstance(entry.get("ParaTabStops"), tuple):
                entry["ParaTabStops"] = tuple(t for t in entry["ParaTabStops"] if t[1] != "DEFAULT")
            entry["parent"] = st.getParentStyle()
            fam_out[name] = entry
        out[fam_name] = fam_out

    page_fam = fams.getByName("PageStyles")
    page_out: dict[str, Any] = {}
    page_style_objs: dict[str, Any] = {}
    for name in sorted(page_fam.getElementNames()):
        st = page_fam.getByName(name)
        page_style_objs[name] = st
        page_out[name] = _page_style_snapshot(st) if st.getPropertyValue("IsPhysical") else None
    out["PageStyles"] = page_out

    num_fam = fams.getByName("NumberingStyles")
    num_out: dict[str, Any] = {}
    for name in sorted(num_fam.getElementNames()):
        st = num_fam.getByName(name)
        if not st.getPropertyValue("IsPhysical"):
            num_out[name] = None
            continue
        rules = st.getPropertyValue("NumberingRules")
        levels: list[dict[str, Any]] = []
        if rules is not None:
            for lvl in range(rules.getCount()):
                raw = {pv.Name: pv.Value for pv in rules.getByIndex(lvl)}
                levels.append({p: _plain(raw[p]) for p in _NUM_LEVEL_PROPS if p in raw})
        num_out[name] = tuple(levels)
    out["NumberingStyles"] = num_out
    return out, page_style_objs


def measure_physical_styles(doc: Any) -> dict[str, Any]:
    """Time reading only ``IsPhysical`` styles (plus ``CharacterStyles/Standard``) before full materialization."""
    t0 = time.perf_counter()
    styles, _page_objs = _physical_styles_snapshot(doc.getStyleFamilies())
    elapsed = time.perf_counter() - t0
    counts = {
        fam_name: (sum(1 for v in fam_map.values() if v is not None), len(fam_map))
        for fam_name, fam_map in styles.items()
    }
    return {"physical_styles_s": round(elapsed, 4), "counts": counts}


def fast_writer_snapshot(doc: Any, *, physical_styles_only: bool = False) -> dict[str, Any]:
    """Batched and deduplicated ``writer_snapshot`` prototype for Idea 5 (lossless parity when ``physical_styles_only=False``)."""
    from plugin.framework.uno_context import enum_has_more, uno_same  # in-function: pythonloader activates before checkout purge
    from tests.edit_checks.writer import (  # in-function: pythonloader activates before checkout purge
        EMPTY_ANCHORS,
        AnchorBlocks,
        DocObjectSplit,
        _FOOTER_TEXT_PROPS,
        _HEADER_TEXT_PROPS,
        _collect_table_names,
        _prop_or_none,
        dedup_hf_shapes,
        normalise_raw_snapshot,
    )
    from tests.writer.doc_builders import body_elements  # in-function: pythonloader activates before checkout purge
    from tests.writer.roundtrip import (  # in-function: pythonloader activates before checkout purge
        _CELL_BORDERS,
        _CHAR,
        _CHART_CLSID,
        _EMBEDDED_PROPS,
        _FRAME_PROPS,
        _GRAPHIC_PROPS,
        _PARA_BATCH,
        _PARA_PLAIN,
        _PARA_STATEFUL,
        _ROW_PROPS,
        _RUBY_PROPS,
        _SECTION_PROPS,
        _SHAPE_PROPS,
        _TABLE,
        _TABLE_PROPS,
        _batch_tolerant,
        _border_line,
        _chart_snapshot,
        _contents,
        _document_properties,
        _field_key_props,
        _field_services,
        _get,
        _graphic_identity,
        _norm_orient_positions,
        _note_settings,
        _page_style_snapshot,
        _plain,
        _styles_snapshot,
        _table_border,
        _text_columns,
        comment_fields_by_name,
        comment_tuple,
        is_range_anchor,
        rank_shape_zorders,
        visible,
    )

    _PARA_WITH_SECTION = _PARA_BATCH + ("TextSection",)
    _VIS_CELL_PROPS = ("BackColor", "VertOrient")
    _PLAIN_COUNT = len(_PARA_PLAIN)
    _STATEFUL_END = _PLAIN_COUNT + len(_PARA_STATEFUL)

    frame_coll = doc.getTextFrames()
    gfx_coll = doc.getGraphicObjects()
    emb_coll = doc.getEmbeddedObjects()
    draw_page = doc.getDrawPage()

    lists: dict[str, int] = {}
    fams = doc.getStyleFamilies()
    named_lists = frozenset(fams.getByName("NumberingStyles").getElementNames())

    def _fast_para(para: Any) -> dict[str, Any]:
        runs: list[tuple[Any, ...]] = []
        open_ruby: list[Any] | None = None
        portions = para.createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            kind = portion.getPropertyValue("TextPortionType")
            if kind == "SoftPageBreak":
                continue
            if kind == "Ruby":
                if open_ruby is None:
                    vals = [v for v, _d in _batch_tolerant(portion, _RUBY_PROPS)]
                    open_ruby = ["Ruby", *vals, ""]
                else:
                    runs.append(tuple(open_ruby))
                    open_ruby = None
            elif kind == "Frame":
                runs.extend(("object", *obj) for obj in _contents(portion))
            elif kind == "Footnote":
                note = portion.getPropertyValue("Footnote")
                runs.append(("Footnote", note.getAnchor().getString(), note.getText().getString()))
            elif kind == "TextField":
                field = portion.getPropertyValue("TextField")
                runs.append(("TextField", _field_services(field), field.getPresentation(False), _field_key_props(field)))
            elif kind == "Annotation":
                field = portion.getPropertyValue("TextField")
                runs.append(
                    (
                        "Annotation",
                        _get(field, "Author"),
                        _get(field, "Content"),
                        bool(_get(field, "ParentName")),
                        bool(_get(field, "Resolved")),
                    )
                )
            elif kind != "Text":
                runs.append((kind, portion.getString(), _get(portion, "IsStart"), _get(portion, "IsCollapsed")))
            else:
                # Single getString() call instead of calling twice per text run.
                text = portion.getString()
                if text:
                    if open_ruby is not None:
                        open_ruby[-1] += text
                    look = tuple(_plain(v) for v in portion.getPropertyValues(_CHAR))
                    if runs and runs[-1][:2] == ("text", look):
                        runs[-1] = ("text", look, runs[-1][2] + text)
                    else:
                        runs.append(("text", look, text))

        pvals = para.getPropertyValues(_PARA_WITH_SECTION)
        out: dict[str, Any] = {"text": para.getString()}
        for name, raw_val in zip(_PARA_PLAIN, pvals[:_PLAIN_COUNT]):
            val = _plain(raw_val)
            if name == "NumberingStyleName" and val and val != "Outline" and val not in named_lists:
                val = "<auto>"
            out[name] = val
        for name, raw_val in zip(_PARA_STATEFUL, pvals[_PLAIN_COUNT:_STATEFUL_END]):
            out[name] = _plain(raw_val)

        list_id = _plain(pvals[_STATEFUL_END])
        sec_raw = pvals[_STATEFUL_END + 1]
        out["section"] = sec_raw.getName() if sec_raw is not None else None
        out["list"] = lists.setdefault(list_id, len(lists)) if list_id else None
        out["runs"] = runs
        out["anchored"] = _contents(para)
        return out

    def _fast_table(table: Any) -> dict[str, Any]:
        cell_names = tuple(table.getCellNames())
        cells: list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]] = []
        for name in cell_names:
            cell = table.getCellByName(name)
            # writer_snapshot reads BackColor, VertOrient, borders, and the cell type;
            # skip cell.getString(), getFormula(), getValue(), and NumberFormat.
            cprops: dict[str, Any] = {p: _get(cell, p) for p in _VIS_CELL_PROPS}
            cprops["ctype"] = cell.getType().value
            for bname in _CELL_BORDERS:
                bval = cell.getPropertyValue(bname)
                cprops[bname] = _border_line(bval) if bval is not None else None
            cells.append((name, "", cprops, _fast_elements(cell)))
        seps_raw = table.getPropertyValue("TableColumnSeparators") or ()
        rows = table.getRows()
        row_count = rows.getCount()
        row_props: list[dict[str, Any]] = []
        for i in range(row_count):
            row = rows.getByIndex(i)
            row_props.append({p: _get(row, p) for p in _ROW_PROPS})
        return {
            "table": table.getName(),
            "rows": row_count,
            "cols": table.getColumns().getCount(),
            "cell_names": cell_names,
            **{p: _get(table, p) for p in _TABLE_PROPS},
            "row_props": row_props,
            "TableColumnSeparators": tuple((s.Position, s.IsVisible) for s in seps_raw),
            "TableBorder2": _table_border(table),
            "cells": cells,
        }

    def _fast_elements(text_obj: Any, *, keep_handles: list[Any] | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in body_elements(text_obj):
            if keep_handles is not None:
                keep_handles.append(item)
            if item.supportsService(_TABLE):
                out.append(_fast_table(item))
            else:
                out.append(_fast_para(item))
        return out

    def _fast_shape_entry(shp: Any, shp_type: str) -> dict[str, Any]:
        shp_text = shp.getString() if shp.supportsService("com.sun.star.drawing.Text") else ""
        if shp_type == "FrameShape":
            return {
                "type": shp_type,
                "AnchorType": _get(shp, "AnchorType"),
                "text": shp_text,
                "ZOrder": _get(shp, "ZOrder"),
            }
        size = shp.getSize()
        # One getProperties() call instead of 32 hasPropertyByName() round trips.
        known = {prop.Name for prop in shp.getPropertySetInfo().getProperties()}
        present = tuple(p for p in _SHAPE_PROPS if p in known)
        sprops: dict[str, Any] = {p: None for p in _SHAPE_PROPS}
        if present:
            for p, v in zip(present, shp.getPropertyValues(present)):
                sprops[p] = _plain(v)
        return {
            "type": shp_type,
            "text": shp_text,
            "size": (size.Width, size.Height),
            "position": _plain(shp.getPosition()),
            **sprops,
        }

    body_handles: list[Any] = []
    body = _fast_elements(doc.getText(), keep_handles=body_handles)

    notes: list[tuple[str, str, list[dict[str, Any]]]] = []
    for kind, coll in (("Footnotes", doc.getFootnotes()), ("Endnotes", doc.getEndnotes())):
        for idx in range(coll.getCount()):
            note = coll.getByIndex(idx)
            notes.append((kind, note.getLabel(), _fast_elements(note.getText())))

    bookmarks: dict[str, tuple[bool, str]] = {}
    bm_anchors: dict[str, Any] = {}
    bm_coll = doc.getBookmarks()
    for name in bm_coll.getElementNames():
        anchor = bm_coll.getByName(name).getAnchor()
        bm_anchors[name] = anchor
        bookmarks[name] = (is_range_anchor(anchor), anchor.getString())

    sections: dict[str, dict[str, Any]] = {}
    sec_coll = doc.getTextSections()
    for name in sec_coll.getElementNames():
        sec = sec_coll.getByName(name)
        svals = sec.getPropertyValues(_SECTION_PROPS)
        sec_entry = {p: _plain(v) for p, v in zip(_SECTION_PROPS, svals)}
        sec_entry["TextColumns"] = _text_columns(sec)
        sections[name] = sec_entry

    frames: list[tuple[str, Any, dict[str, Any], list[dict[str, Any]]]] = []
    frame_objs: dict[str, Any] = {}
    for name in sorted(frame_coll.getElementNames()):
        frame = frame_coll.getByName(name)
        frame_objs[name] = frame
        fprops = _norm_orient_positions({p: _get(frame, p) for p in _FRAME_PROPS})
        frames.append((name, _get(frame, "AnchorType"), fprops, _fast_elements(frame.getText())))

    graphics: list[tuple[str, Any, int, int, dict[str, Any]]] = []
    gfx_objs: dict[str, Any] = {}
    for name in sorted(gfx_coll.getElementNames()):
        g = gfx_coll.getByName(name)
        gfx_objs[name] = g
        size = g.getSize()
        gprops = _norm_orient_positions({p: _get(g, p) for p in _GRAPHIC_PROPS})
        gprops["graphic"] = _graphic_identity(g)
        graphics.append((name, _get(g, "AnchorType"), size.Width, size.Height, gprops))

    embedded: list[tuple[str, Any, Any, tuple[int, int], dict[str, Any], dict[str, Any] | None]] = []
    emb_objs: dict[str, Any] = {}
    for name in sorted(emb_coll.getElementNames()):
        e = emb_coll.getByName(name)
        emb_objs[name] = e
        size = e.getSize()
        clsid = _get(e, "CLSID")
        eprops = _norm_orient_positions({p: _get(e, p) for p in _EMBEDDED_PROPS})
        chart = _chart_snapshot(e) if isinstance(clsid, str) and clsid.upper() == _CHART_CLSID else None
        embedded.append((name, _get(e, "AnchorType"), clsid, (size.Width, size.Height), eprops, chart))

    idx_coll = doc.getDocumentIndexes()
    indexes = tuple(
        (idx_coll.getByIndex(i).getName(), idx_coll.getByIndex(i).getServiceName()) for i in range(idx_coll.getCount())
    )

    fields: list[tuple[tuple[str, ...], str, tuple[tuple[str, Any], ...]]] = []
    ann_fields: list[Any] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        services = _field_services(fld)
        if "Annotation" in services:
            ann_fields.append(fld)
        else:
            fields.append((services, fld.getPresentation(False), _field_key_props(fld)))
    ann_by_name = comment_fields_by_name(ann_fields)
    comment_pairs = [(comment_tuple(fld, ann_by_name), fld) for fld in ann_fields]
    comment_pairs.sort(key=lambda pair: repr(pair[0]))
    comments = [pair[0] for pair in comment_pairs]

    # Styles (once!) — reuse PageStyles for both styles snapshot and used page_styles.
    if physical_styles_only:
        styles_all, page_style_objs = _physical_styles_snapshot(fams)
    else:
        styles_all = _styles_snapshot(doc)
        page_fam = fams.getByName("PageStyles")
        page_style_objs = {sname: page_fam.getByName(sname) for sname in styles_all["PageStyles"]}

    # Used page styles & header/footer regions (reusing styles_all["PageStyles"] instead of re-reading!).
    cur = doc.getText().createTextCursor()
    first_page_style = _get(cur, "PageStyleName")
    page_styles: dict[str, dict[str, Any]] = {}
    page_regions: dict[str, Any] = {}
    hf_texts: list[tuple[str, str, Any]] = []
    queue: list[str] = []
    if isinstance(first_page_style, str) and first_page_style:
        queue.append(first_page_style)
    for item in body:
        pdesc = item.get("PageDescName")
        if isinstance(pdesc, str) and pdesc:
            queue.append(pdesc)
    seen_ps: set[str] = set()
    while queue:
        sname = queue.pop(0)
        if sname in seen_ps or sname not in page_style_objs:
            continue
        seen_ps.add(sname)
        st = page_style_objs[sname]
        ps_snap = styles_all["PageStyles"].get(sname)
        if ps_snap is None:
            ps_snap = _page_style_snapshot(st)
        page_styles[sname] = ps_snap
        follow = ps_snap.get("FollowStyle")
        if isinstance(follow, str) and follow and follow not in seen_ps:
            queue.append(follow)
        for part_name, on_prop, props in (
            ("header", "HeaderIsOn", _HEADER_TEXT_PROPS),
            ("footer", "FooterIsOn", _FOOTER_TEXT_PROPS),
        ):
            if ps_snap.get(on_prop) is not True:
                continue
            for prop in props:
                region = _prop_or_none(st, prop)
                if region is not None:
                    rkey = f"{sname}/{prop}"
                    page_regions[rkey] = _fast_elements(region)
                    hf_texts.append((part_name, rkey, region))

    # Region heights directly from already-read page_styles (0 extra UNO calls!).
    region_heights: dict[str, tuple[int, int]] = {
        sname: (
            int(ps.get("HeaderHeight") or 0) if ps.get("HeaderIsOn") is True else 0,
            int(ps.get("FooterHeight") or 0) if ps.get("FooterIsOn") is True else 0,
        )
        for sname, ps in page_styles.items()
    }

    # Single-pass object splitting (reusing hf_texts, frame/gfx/emb handles, and DrawPage without duplicate shape_entry).
    table_regions: dict[str, tuple[str, str]] = {}
    for region_key, raw_reg_els in page_regions.items():
        part_name = "header" if "/Header" in region_key else "footer"
        _collect_table_names(raw_reg_els, table_regions, (part_name, region_key))

    def locate(anchor: Any, seen_frames: set[str] | None = None) -> tuple[str, str] | None:
        if anchor is None:
            return None
        atxt = anchor.getText()
        if atxt is None:
            return None
        impl = atxt.getImplementationName()
        if impl == "SwXHeadFootText":
            for part_name, region_key, region_text in hf_texts:
                if uno_same(atxt, region_text):
                    return part_name, region_key
            return None
        if impl == "SwXCell":
            tbl = atxt.createTextCursorByRange(anchor.getStart()).getPropertyValue("TextTable")
            return table_regions.get(tbl.getName()) if tbl is not None else None
        if impl == "SwXTextFrame":
            frm = atxt.createTextCursorByRange(anchor.getStart()).getPropertyValue("TextFrame")
            if frm is not None:
                fname = frm.getName()
                visited = set() if seen_frames is None else seen_frames
                if fname not in visited:
                    visited.add(fname)
                    return locate(frm.getAnchor(), visited)
        return None

    body_shapes_list: list[dict[str, Any]] = []
    body_frame_names: set[str] = set()
    hf_named_shapes: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    hf_unnamed_shapes: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for idx in range(draw_page.getCount()):
        shp = draw_page.getByIndex(idx)
        if shp is None:
            continue
        name = shp.getName()
        shp_type = shp.getShapeType()
        loc = locate(shp.getAnchor())
        if loc is None:
            if shp_type == "FrameShape":
                if name in body_frame_names:
                    continue
                body_frame_names.add(name)
            body_shapes_list.append(_fast_shape_entry(shp, shp_type))
            continue
        if shp_type == "FrameShape":
            continue
        entry = _fast_shape_entry(shp, shp_type)
        if name:
            key = (*loc, shp_type, name)
            prev = hf_named_shapes.get(key)
            if (
                prev is None
                or (not prev["text"] and entry["text"])
                or (not prev.get("RotateAngle") and entry.get("RotateAngle"))
            ):
                hf_named_shapes[key] = entry
        else:
            hf_unnamed_shapes.setdefault(loc, []).append(entry)

    hf_shapes: dict[tuple[str, str], list[dict[str, Any]]] = {}
    all_locs = set(hf_unnamed_shapes) | {(p, r) for p, r, _st, _nm in hf_named_shapes}
    for loc in all_locs:
        named_for_loc = [entry for (p, r, _st, _nm), entry in hf_named_shapes.items() if (p, r) == loc]
        unnamed_for_loc = dedup_hf_shapes(hf_unnamed_shapes.get(loc, ()))
        hf_shapes[loc] = list(rank_shape_zorders([*named_for_loc, *unnamed_for_loc]))

    doc_objects = DocObjectSplit(
        frame_locs={name: loc for name, obj in frame_objs.items() if (loc := locate(obj.getAnchor())) is not None},
        graphic_locs={name: loc for name, obj in gfx_objs.items() if (loc := locate(obj.getAnchor())) is not None},
        embedded_locs={name: loc for name, obj in emb_objs.items() if (loc := locate(obj.getAnchor())) is not None},
        body_shapes=rank_shape_zorders(body_shapes_list),
        hf_shapes=hf_shapes,
    )

    # Anchor blocks reusing body_handles (0 extra body_elements / supportsService / getTextFields calls!).
    if not bookmarks and not comments:
        anchor_blocks = EMPTY_ANCHORS
    else:
        body_table_blocks: dict[str, int] = {}
        para_items: list[tuple[int, Any]] = []
        for idx, (item, handle) in enumerate(zip(body, body_handles)):
            if "table" in item:
                _collect_table_names([item], body_table_blocks, idx)
            else:
                para_items.append((idx, handle))
        body_text = doc.getText()
        block_count = len(body_handles)

        def point_block(point: Any, *, is_start: bool) -> int | None:
            pt_text = point.getText()
            if pt_text is None:
                return None
            if pt_text.getImplementationName() == "SwXCell":
                tbl = pt_text.createTextCursorByRange(point.getStart()).getPropertyValue("TextTable")
                return body_table_blocks.get(tbl.getName()) if tbl is not None else None
            if not uno_same(pt_text, body_text):
                return None
            if not para_items:
                return (0 if is_start else block_count - 1) if block_count > 0 else None
            if is_start:
                lo, hi = 0, len(para_items)
                while lo < hi:
                    mid = (lo + hi) // 2
                    if body_text.compareRegionStarts(point, para_items[mid][1].getEnd()) >= 0:
                        hi = mid
                    else:
                        lo = mid + 1
                if lo == len(para_items):
                    return min(para_items[-1][0] + 1, block_count - 1)
                if body_text.compareRegionStarts(point, para_items[lo][1].getStart()) > 0:
                    return (para_items[lo - 1][0] + 1) if lo > 0 else 0
                return para_items[lo][0]
            lo, hi = -1, len(para_items) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if body_text.compareRegionStarts(para_items[mid][1].getStart(), point) >= 0:
                    lo = mid
                else:
                    hi = mid - 1
            if lo == -1:
                return max(para_items[0][0] - 1, 0)
            if body_text.compareRegionStarts(para_items[lo][1].getEnd(), point) > 0:
                return (para_items[lo + 1][0] - 1) if lo + 1 < len(para_items) else block_count - 1
            return para_items[lo][0]

        def anchor_span(anchor: Any) -> tuple[int, int] | None:
            lo = point_block(anchor.getStart(), is_start=True)
            hi = point_block(anchor.getEnd(), is_start=False)
            if lo is not None and hi is not None:
                return (min(lo, hi), max(lo, hi))
            if lo is not None:
                return (lo, lo)
            if hi is not None:
                return (hi, hi)
            return None

        anchor_blocks = AnchorBlocks(
            bookmarks={name: anchor_span(anc) for name, anc in bm_anchors.items()},
            comments=[anchor_span(fld.getAnchor()) for _tup, fld in comment_pairs],
        )

    raw = {
        "direct_pairs": False,
        "body": body,
        "notes": notes,
        "note_settings": _note_settings(doc),
        "bookmarks": bookmarks,
        "sections": sections,
        "frames": frames,
        "graphics": graphics,
        "embedded": embedded,
        "shapes": (),
        "indexes": indexes,
        "fields": sorted(fields, key=repr),
        "comments": comments,
        "first_page_style": first_page_style,
        "page_styles": page_styles,
        "page_regions": page_regions,
        "styles": styles_all,
        "document": _document_properties(doc),
        "redlines": doc.getRedlines().getCount(),
    }
    return normalise_raw_snapshot(
        raw,
        visible(raw),
        doc_objects,
        anchor_blocks=anchor_blocks,
        region_heights=region_heights,
    )


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    return value


def _snap_digest(snap: dict[str, Any]) -> str:
    payload = json.dumps(_to_jsonable(snap), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _measure_doc_suite(
    ctx: Any,
    doc: Any,
    *,
    mode: str,
    doc_name: str,
    run_full_edit: bool = True,
) -> dict[str, Any]:
    """Run all snapshot/save/edit timings on *doc* (caller may be URP or in-process)."""
    from tests.edit_checks.core import check_edits  # in-function: pythonloader activates before checkout purge
    from tests.edit_checks.writer import REPLACE_WORD, WRITER_APP, writer_snapshot  # in-function: pythonloader boundary
    from tests.writer.doc_builders import reloaded_as, reloaded_as_docx  # in-function: pythonloader boundary
    from tests.writer.roundtrip import _styles_snapshot  # in-function: pythonloader boundary

    # 1. Measure physical-only styles FIRST before full writer_snapshot materializes all built-ins.
    phys = measure_physical_styles(doc)

    # 2. Measure fast_writer_snapshot(physical_styles_only=True) while built-ins are still unmaterialized.
    t0 = time.perf_counter()
    _ = fast_writer_snapshot(doc, physical_styles_only=True)
    fast_phys_s = time.perf_counter() - t0

    # 3. Measure flat ODF export + XML parse/canonicalize.
    fodt = measure_fodt_snapshot(doc)

    # 4. Measure baseline writer_snapshot(doc) (also warms/materializes built-in styles as today).
    t0 = time.perf_counter()
    orig_snap = writer_snapshot(doc)
    cold_orig_snap_s = time.perf_counter() - t0
    orig_snap_s = cold_orig_snap_s

    # 5. Measure _styles_snapshot(doc) alone for breakdown.
    t0 = time.perf_counter()
    _ = _styles_snapshot(doc)
    styles_only_s = time.perf_counter() - t0

    # 6. Measure fast_writer_snapshot(physical_styles_only=False) and verify parity with orig_snap.
    t0 = time.perf_counter()
    fast_snap = fast_writer_snapshot(doc, physical_styles_only=False)
    fast_snap_s = time.perf_counter() - t0
    parity_ok = fast_snap == orig_snap

    # In-process, take three warm alternating orig/fast pairs so one-time style materialization
    # does not inflate the baseline against the batched snapshot. Leave URP single-sample to keep
    # Big runs within a few minutes.
    if mode == "inproc":
        warm_orig: list[float] = []
        warm_fast: list[float] = []
        for _idx in range(3):
            t_o = time.perf_counter()
            o_snap = writer_snapshot(doc)
            warm_orig.append(time.perf_counter() - t_o)
            t_f = time.perf_counter()
            f_snap = fast_writer_snapshot(doc, physical_styles_only=False)
            warm_fast.append(time.perf_counter() - t_f)
            if o_snap != orig_snap or f_snap != orig_snap:
                parity_ok = False
        orig_snap_s = statistics.median(warm_orig)
        fast_snap_s = statistics.median(warm_fast)

    # 7. Measure save + reopen + snapshot (.odt and .docx), separating I/O from snapshot.
    t0 = time.perf_counter()
    with reloaded_as(ctx, doc, ".odt", "writer8") as odt_doc:
        t_odt_load = time.perf_counter()
        odt_snap = writer_snapshot(odt_doc)
        t_odt_snap = time.perf_counter()
        odt_fodt = measure_fodt_snapshot(odt_doc)
        t_odt_after = time.perf_counter()
    t_odt_close = time.perf_counter()

    t1 = time.perf_counter()
    with reloaded_as_docx(ctx, doc) as docx_doc:
        t_docx_load = time.perf_counter()
        docx_snap = writer_snapshot(docx_doc)
        t_docx_snap = time.perf_counter()
        docx_fodt = measure_fodt_snapshot(docx_doc)
        t_docx_after = time.perf_counter()
    t_docx_close = time.perf_counter()

    odt_io_s = (t_odt_load - t0) + (t_odt_close - t_odt_after)
    odt_snap_s = t_odt_snap - t_odt_load
    docx_io_s = (t_docx_load - t1) + (t_docx_close - t_docx_after)
    docx_snap_s = t_docx_snap - t_docx_load

    # 8. Measure one real edit through check_edits (reusing base_open & base_saved, matching run.py).
    # Skip repeating 4 full URP snapshots on Big (projected from measured components); always run in-proc.
    one_edit_failures: list[str] = []
    if run_full_edit:
        base_saved = {".odt": odt_snap, ".docx": docx_snap}
        doc.getUndoManager().clear()
        t_edit0 = time.perf_counter()
        failures = check_edits(
            ctx,
            doc,
            WRITER_APP,
            [REPLACE_WORD],
            seed=7,
            initial_snapshot=orig_snap,
            initial_saved=base_saved,
        )
        one_edit_s = time.perf_counter() - t_edit0
        one_edit_failures = [f"{f.check}: {f.details[:120]}" for f in failures]
        one_edit_measured = True
    else:
        one_edit_s = 2.0 * orig_snap_s + odt_io_s + odt_snap_s + docx_io_s + docx_snap_s
        one_edit_measured = False

    return {
        "mode": mode,
        "doc": doc_name,
        "paragraphs": int(doc.getPropertyValue("ParagraphCount")),
        "tables": int(doc.getTextTables().getCount()),
        "orig_snap_s": round(orig_snap_s, 4),
        "cold_orig_snap_s": round(cold_orig_snap_s, 4),
        "styles_only_s": round(styles_only_s, 4),
        "body_rest_s": round(max(0.0, orig_snap_s - styles_only_s), 4),
        "phys_styles_s": phys["physical_styles_s"],
        "phys_counts": phys["counts"],
        "fast_snap_s": round(fast_snap_s, 4),
        "fast_phys_snap_s": round(fast_phys_s, 4),
        "parity_ok": parity_ok,
        "snap_digest": _snap_digest(orig_snap),
        "fodt": fodt,
        "odt_io_s": round(odt_io_s, 4),
        "odt_snap_s": round(odt_snap_s, 4),
        "odt_fodt_s": odt_fodt["total_s"],
        "docx_io_s": round(docx_io_s, 4),
        "docx_snap_s": round(docx_snap_s, 4),
        "docx_fodt_s": docx_fodt["total_s"],
        "save_both_orig_s": round(odt_io_s + odt_snap_s + docx_io_s + docx_snap_s, 4),
        "save_both_fast_s": round(odt_io_s + fast_snap_s + docx_io_s + fast_snap_s, 4),
        "save_both_fodt_s": round(
            odt_io_s + float(odt_fodt["total_s"]) + docx_io_s + float(docx_fodt["total_s"]), 4
        ),
        "one_edit_s": round(one_edit_s, 4),
        "one_edit_measured": one_edit_measured,
        "one_edit_failures": one_edit_failures,
    }


def _open_bench_doc(ctx: Any, doc_name: DocSize, fodt_paths: dict[str, str]) -> Any:
    """Open *doc_name* (``small``, ``medium``, or ``big``) as a hidden Writer document."""
    from tests.edit_checks.writer import basic_document  # in-function: pythonloader boundary

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    hidden = PropertyValue()
    hidden.Name, hidden.Value = "Hidden", True
    if doc_name == "small":
        doc = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden,))
        basic_document(doc)
        return doc
    url = uno.systemPathToFileUrl(fodt_paths[doc_name])
    doc = desktop.loadComponentFromURL(url, "_blank", 0, (hidden,))
    if doc is None:
        raise AssertionError(f"failed to load {url}")
    return doc


# --- In-process XJob inside soffice (Idea 1) --------------------------------


def _use_checkout_in_soffice(ctx: Any) -> None:
    """Ensure ``soffice`` imports ``plugin`` and ``tests`` from this checkout and bootstraps tools."""
    os.environ["WRITERAGENT_UNO_THREAD_GUARD"] = "0"
    os.environ["WRITERAGENT_TESTING"] = "1"
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    for mod_name in [n for n in sys.modules if n.split(".")[0] == "plugin"]:
        del sys.modules[mod_name]

    import plugin.framework.config as config_mod  # in-function: after purging installed OXT modules
    from plugin import app  # in-function: after purging installed OXT modules
    from plugin.framework.queue_executor import install_from_environ  # in-function: after purge
    from plugin.framework.uno_context import set_fallback_ctx  # in-function: after purge
    from plugin.main import bind  # in-function: after purge
    from tests.edit_checks.run import disable_review_mode  # in-function: after purge

    set_fallback_ctx(ctx)
    config_mod.init_config(ctx)
    disable_review_mode()
    if not app.is_bound():
        bind()
    # On a bare soffice, Python starts on the URP bridge thread (pythonInit,
    # pyuno/source/loader/pyuno_loader.cxx:198), and PyUNO allocates a new thread state on every
    # upcall (PyThreadAttach, pyuno/source/module/pyuno_runtime.cxx:966-989), so each notify()
    # runs on a fresh _DummyThread and must designate the VCL thread before bootstrap/tools.
    install_from_environ(designated=threading.current_thread())
    app.bootstrap(ctx=ctx)


class _MainThreadBench(unohelper.Base, XCallback):
    """Run in-process measurements on ``soffice``'s main thread."""

    def __init__(self, ctx: Any, payload: dict[str, Any]) -> None:
        self.ctx = ctx
        self.payload = payload
        self.reply: dict[str, Any] = {}
        self.done = threading.Event()

    def notify(self, _data: Any) -> None:
        try:
            _use_checkout_in_soffice(self.ctx)
            from plugin.tests.testing_utils import TestingFactory  # in-function: after checkout bootstrap

            results: list[dict[str, Any]] = []
            fodt_paths: dict[str, str] = self.payload["fodt_paths"]
            for doc_name in self.payload["docs"]:
                doc = _open_bench_doc(self.ctx, doc_name, fodt_paths)
                try:
                    results.append(_measure_doc_suite(self.ctx, doc, mode="inproc", doc_name=doc_name))
                finally:
                    TestingFactory.close_doc(doc)
            self.reply = {"results": results}
        except BaseException:
            self.reply = {"error": traceback.format_exc()}
        finally:
            self.done.set()


class EditCheckSpeedBench(unohelper.Base, XJob):
    """UNO ``XJob`` that dispatches the edit-check speed benchmark onto ``soffice``'s main thread."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def execute(self, args: Any) -> str:
        payload = json.loads({a.Name: a.Value for a in args}["payload"])
        call = _MainThreadBench(self.ctx, payload)
        poster = self.ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.AsyncCallback", self.ctx)
        poster.addCallback(call, None)
        call.done.wait()
        return json.dumps(call.reply)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(EditCheckSpeedBench, IMPL_NAME, ("com.sun.star.task.Job",))


def run_in_soffice(ctx: Any, docs: list[DocSize], fodt_paths: dict[str, str]) -> list[dict[str, Any]]:
    """Run the exact same benchmark inside ``soffice``'s process on its main thread."""
    loader = ctx.getServiceManager().createInstanceWithContext("com.sun.star.loader.Python", ctx)
    factory = loader.activate(IMPL_NAME, "", uno.systemPathToFileUrl(__file__), None)
    payload = json.dumps({"docs": docs, "fodt_paths": fodt_paths})
    raw = factory.createInstanceWithContext(ctx).execute((NamedValue("payload", payload),))
    reply = json.loads(raw)
    if "error" in reply:
        raise AssertionError(reply["error"])
    return reply["results"]


def run_benchmarks(
    ctx: Any,
    docs: list[DocSize] | None = None,
    *,
    modes: tuple[str, ...] = ("urp", "inproc"),
) -> dict[str, Any]:
    """Run URP and/or in-process benchmarks on *docs* and return structured results."""
    from plugin.tests.testing_utils import TestingFactory  # in-function: pythonloader boundary

    selected: list[DocSize] = list(docs) if docs is not None else ["small", "medium", "big"]
    work_dir = Path(tempfile.mkdtemp(prefix="wa-edit-speed-bench-"))
    try:
        fodt_paths: dict[str, str] = {}
        for spec in (MEDIUM_SPEC, BIG_SPEC):
            if spec.name in selected:
                p = work_dir / f"{spec.name}.fodt"
                p.write_text(build_bench_fodt(spec), encoding="utf-8")
                fodt_paths[spec.name] = str(p)

        urp_results: list[dict[str, Any]] = []
        if "urp" in modes:
            for doc_name in selected:
                doc = _open_bench_doc(ctx, doc_name, fodt_paths)
                try:
                    res = _measure_doc_suite(
                        ctx, doc, mode="urp", doc_name=doc_name, run_full_edit=(doc_name != "big")
                    )
                    urp_results.append(res)
                    print(
                        f"[urp] {doc_name}: snap={res['orig_snap_s']}s styles={res['styles_only_s']}s "
                        f"phys={res['phys_styles_s']}s fast={res['fast_snap_s']}s "
                        f"fast_phys={res['fast_phys_snap_s']}s fodt={res['fodt']['total_s']}s "
                        f"save_both={res['save_both_orig_s']}s parity={res['parity_ok']}",
                        flush=True,
                    )
                finally:
                    TestingFactory.close_doc(doc)

        inproc_results: list[dict[str, Any]] = []
        if "inproc" in modes:
            inproc_results = run_in_soffice(ctx, selected, fodt_paths)
            for res in inproc_results:
                print(
                    f"[inproc] {res['doc']}: snap={res['orig_snap_s']}s styles={res['styles_only_s']}s "
                    f"phys={res['phys_styles_s']}s fast={res['fast_snap_s']}s "
                    f"fast_phys={res['fast_phys_snap_s']}s fodt={res['fodt']['total_s']}s "
                    f"save_both={res['save_both_orig_s']}s edit={res['one_edit_s']}s "
                    f"parity={res['parity_ok']}",
                    flush=True,
                )

        return {"urp": urp_results, "inproc": inproc_results}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def format_report(data: dict[str, Any]) -> str:
    """Format a compact comparison table from :func:`run_benchmarks` output."""
    urp_by = {r["doc"]: r for r in data["urp"]}
    inp_by = {r["doc"]: r for r in data["inproc"]}
    lines: list[str] = []
    lines.append("=== Edit-check speed benchmark (seconds) ===")
    header = (
        f"{'Metric':<38} | {'Small':>9} | {'Medium':>9} | {'Big':>9}"
    )
    lines.append(header)
    lines.append("-" * len(header))

    def row(label: str, getter: Any) -> None:
        vals = []
        for name in ("small", "medium", "big"):
            if name in urp_by and name in inp_by:
                vals.append(f"{getter(urp_by[name], inp_by[name]):>9}")
            else:
                vals.append(f"{'n/a':>9}")
        lines.append(f"{label:<38} | {' | '.join(vals)}")

    # "~" marks a projected time: the edit was not run for that document.
    def _edit_time_str(rec: dict[str, Any]) -> str:
        return f"{'' if rec['one_edit_measured'] else '~'}{rec['one_edit_s']:.3f}s"

    row("Paragraphs (LO ParagraphCount)", lambda u, _i: str(u["paragraphs"]))
    row("Tables", lambda u, _i: str(u["tables"]))
    row("Baseline URP: 1 snapshot", lambda u, _i: f"{u['orig_snap_s']:.3f}s")
    row("  - styles part", lambda u, _i: f"{u['styles_only_s']:.3f}s")
    row("  - body + tables + rest", lambda u, _i: f"{u['body_rest_s']:.3f}s")
    row("Baseline URP: save+reopen+read (both)", lambda u, _i: f"{u['save_both_orig_s']:.3f}s")
    row("Baseline URP: 1 edit (reused base)", lambda u, _i: _edit_time_str(u))
    row("Idea 1 In-proc: 1 snapshot", lambda _u, i: f"{i['orig_snap_s']:.3f}s")
    row("  - styles part", lambda _u, i: f"{i['styles_only_s']:.3f}s")
    row("  - body + tables + rest", lambda _u, i: f"{i['body_rest_s']:.3f}s")
    row("Idea 1 In-proc: save+reopen+read both", lambda _u, i: f"{i['save_both_orig_s']:.3f}s")
    row("  - .odt I/O vs snap", lambda _u, i: f"{i['odt_io_s']:.2f}/{i['odt_snap_s']:.2f}")
    row("  - .docx I/O vs snap", lambda _u, i: f"{i['docx_io_s']:.2f}/{i['docx_snap_s']:.2f}")
    row("Idea 1 In-proc: 1 edit (reused base)", lambda _u, i: _edit_time_str(i))
    row("Idea 2 FODT over URP: export+parse", lambda u, _i: f"{u['fodt']['total_s']:.3f}s")
    row("  - export / parse", lambda u, _i: f"{u['fodt']['export_s']:.2f}/{u['fodt']['parse_s']:.2f}")
    row("Idea 2 FODT save+reopen+read (both)", lambda u, _i: f"{u['save_both_fodt_s']:.3f}s")
    row("Idea 3 URP: physical styles only", lambda u, _i: f"{u['phys_styles_s']:.3f}s")
    row("Idea 3 In-proc: physical styles only", lambda _u, i: f"{i['phys_styles_s']:.3f}s")
    row("Idea 5 URP: batched 1 snapshot", lambda u, _i: f"{u['fast_snap_s']:.3f}s")
    row("Idea 5+3 URP: batched+phys snapshot", lambda u, _i: f"{u['fast_phys_snap_s']:.3f}s")
    row("Idea 5 In-proc: batched 1 snapshot", lambda _u, i: f"{i['fast_snap_s']:.3f}s")
    row("Idea 5+3 In-proc: batched+phys snap", lambda _u, i: f"{i['fast_phys_snap_s']:.3f}s")
    row("Parity (URP==InProc & Fast==Orig)", lambda u, i: str(u["parity_ok"] and i["parity_ok"] and u["snap_digest"] == i["snap_digest"]))
    def _edit_fail_str(rec: dict[str, Any]) -> str:
        return str(len(rec["one_edit_failures"])) if rec["one_edit_measured"] else "n/a"

    row("1-edit failures (URP / InProc)", lambda u, i: f"{_edit_fail_str(u)}/{_edit_fail_str(i)}")
    return "\n".join(lines)


_VALID_DOCS: tuple[DocSize, ...] = ("small", "medium", "big")
_VALID_MODES: tuple[str, ...] = ("urp", "inproc")


def _benchmark_exit_code(data: dict[str, Any]) -> int:
    for bucket in (data["urp"], data["inproc"]):
        for rec in bucket:
            if not rec["parity_ok"] or rec["one_edit_failures"]:
                return 1
    urp_by = {r["doc"]: r for r in data["urp"]}
    inp_by = {r["doc"]: r for r in data["inproc"]}
    for name in urp_by.keys() & inp_by.keys():
        if urp_by[name]["snap_digest"] != inp_by[name]["snap_digest"]:
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Launch an isolated headless ``soffice`` and print benchmark results."""
    import plugin.testing_runner as tr  # in-function: CLI-only weight, keeps pythonloader activation light
    from plugin.tests.testing_utils import TestingFactory  # in-function: CLI-only weight
    from tests.edit_checks.run import _start_worker_soffice, disable_review_mode  # in-function: CLI-only weight

    parser = argparse.ArgumentParser(description="Measure edit-check speed ideas on small, medium, and big Writer docs.")
    parser.add_argument(
        "--docs",
        default="small,medium,big",
        help="Comma-separated document sizes to run (small,medium,big).",
    )
    parser.add_argument(
        "--modes",
        default="urp,inproc",
        help="Comma-separated execution modes (urp,inproc).",
    )
    args = parser.parse_args(argv)
    docs: list[DocSize] = []
    for raw_doc in (d.strip() for d in args.docs.split(",") if d.strip()):
        if raw_doc == "small":
            docs.append("small")
        elif raw_doc == "medium":
            docs.append("medium")
        elif raw_doc == "big":
            docs.append("big")
        else:
            parser.error(f"unknown --docs value {raw_doc!r} (valid: {', '.join(_VALID_DOCS)})")
    if not docs:
        parser.error("--docs must name at least one document size")

    modes_list: list[str] = []
    for raw_mode in (m.strip() for m in args.modes.split(",") if m.strip()):
        if raw_mode not in _VALID_MODES:
            parser.error(f"unknown --modes value {raw_mode!r} (valid: {', '.join(_VALID_MODES)})")
        modes_list.append(raw_mode)
    if not modes_list:
        parser.error("--modes must name at least one execution mode")
    modes = tuple(modes_list)

    os.environ["WRITERAGENT_TESTING"] = "1"
    profile_dir = Path(tempfile.mkdtemp(prefix="wa-speed-bench-profile-")).resolve()
    keeper: Any = None
    rc = 0
    try:
        ctx = _start_worker_soffice(profile_dir)
        tr._rebootstrap_ctx(ctx)
        disable_review_mode()
        keeper = tr._open_keeper(ctx)
        data = run_benchmarks(ctx, docs=docs, modes=modes)
        if data["urp"] and data["inproc"]:
            print(format_report(data), flush=True)
        print("\nRAW_JSON=" + json.dumps(data), flush=True)
        rc = _benchmark_exit_code(data)
    finally:
        if keeper is not None:
            try:
                TestingFactory.close_doc(keeper)
            except Exception:
                log.debug("keeper close failed during benchmark teardown", exc_info=True)
        tr._terminate_bootstrap_soffice()
        shutil.rmtree(profile_dir, ignore_errors=True)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(rc)


if __name__ == "__main__":
    raise SystemExit(main())
