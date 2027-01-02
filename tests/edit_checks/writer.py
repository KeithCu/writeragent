# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer application adapter and starter edit actions for :mod:`tests.edit_checks`."""

from __future__ import annotations

import atexit
import hashlib
import os
import random
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Any

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH

from plugin.doc.text_helpers import iter_annotations
from plugin.doc.text_helpers import iter_elements
from plugin.framework.i18n import _
from plugin.framework.uno_context import enum_has_more, uno_same
from plugin.tests.testing_utils import TestingFactory
from plugin.writer.edit_locks import HORI_FULL, PARA_ADJUST_LEFT, PARA_ADJUST_START, TD_PARA_STYLE
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from plugin.writer.specialized.indexes import index_kind_from_uno
from plugin.writer.watermark import TEXT_WATERMARK_PREFIX
from tests.edit_checks.core import Action, App, AppTarget, Call, Failure
from tests.edit_checks.recipes import BASIC_RECIPE, build as build_recipe
from tests.edit_checks.saved_files import check_saved_file, new_file_problems
from tests.edit_checks.sections import SECTION_PASSWORD
from tests.edit_checks.writer_catalog import ACTIONS, ACTIONS_BY_NAME, FIXTURE_KEYS, KNOWN_FAILURES
from tests.edit_checks.writer_helpers import all_searchable_texts, comparable_block
from tests.edit_checks.writer_types import Allowed, HeaderTableKind, NO_CHANGE, WriterSnap
from tests.testing_utils import logo_32_path
from tests.writer.doc_builders import (
    add_comment,
    body_elements,
    body_paragraphs,
    insert_named_table,
    insert_section,
    insert_toc,
    insert_watermark_shape,
    reloaded_as,
    reloaded_as_docx,
    seed_styled_body,
    select_phrase,
    wipe_writer_doc,
)
from tests.writer.roundtrip import (
    ACCENT1_RGB,
    CHART_CLSID,
    THEME_ACCENT1,
    SnapshotParts,
    differences as roundtrip_differences,
    header_footer_texts,
    rank_shape_zorders,
    snapshot,
    visible,
    visible_elements,
)

# Fields whose rendered presentation depends on layout, pagination, headings, document counts, file path, or wall-clock time.
_DYNAMIC_FIELDS = frozenset({
    "Chapter",
    "PageNumber",
    "PageCount",
    "PageCountRange",
    "DateTime",
    "ChangeDateTime",
    "CreateDateTime",
    "PrintDateTime",
    "EditTime",
    "GetReference",
    "ReferencePageGet",
    "CharacterCount",
    "WordCount",
    "ParagraphCount",
    "TableCount",
    "GraphicObjectCount",
    "EmbeddedObjectCount",
    "FileName",
})
_COMMENT_PORTIONS = frozenset({"Annotation", "AnnotationEnd"})
# Portions ``apply_content`` disregards when it decides whether to reuse an empty boundary paragraph. At the
# end, ``_cursor_paragraph_has_content`` (plugin/writer/html_insert.py) ignores ``Redline`` (the raw snapshot
# already drops ``SoftPageBreak``). At the start, ``_should_insert_into_empty_paragraph`` asks whether the
# cursor is at both ends of the paragraph, so a bookmark, which has no width, is disregarded too.
_END_EMPTY_PORTIONS = frozenset({"Redline"})
_START_EMPTY_PORTIONS = frozenset({"Redline", "Bookmark"})
# com.sun.star.text.HoriOrientation LEFT (3), and FULL, as ``table_has_formatting`` accepts them.
_PLAIN_TABLE_HORI_ORIENT = frozenset({3, HORI_FULL})
_PLAIN_CELL_STYLES = frozenset({"", TD_PARA_STYLE, "Standard"})
_PLAIN_CELL_ADJUST = frozenset({PARA_ADJUST_LEFT, PARA_ADJUST_START})
_CELL_BORDER_PROPS = ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
_HEADER_PAGE_PROPS = frozenset({
    "HeaderIsOn",
    "HeaderHeight",
    "HeaderIsDynamicHeight",
    "HeaderBodyDistance",
    "HeaderDynamicSpacing",
    "HeaderLeftMargin",
    "HeaderRightMargin",
    "HeaderIsShared",
})
_FOOTER_PAGE_PROPS = frozenset({
    "FooterIsOn",
    "FooterHeight",
    "FooterIsDynamicHeight",
    "FooterBodyDistance",
    "FooterDynamicSpacing",
    "FooterLeftMargin",
    "FooterRightMargin",
    "FooterIsShared",
})
_HEADER_FOOTER_PAGE_PROPS = _HEADER_PAGE_PROPS | _FOOTER_PAGE_PROPS | frozenset({"FirstIsShared"})
_DOCX_HELPER_CHAR_STYLE_PREFIX = "ListLabel "
# STR_POOLCHR_BULLET_LEVEL ("Bullets", sw/inc/strings.hrc:44) is emitted by .docx export for bullet lists.
_DOCX_HELPER_CHAR_STYLES = frozenset({"Bullets"})
_DOCX_HELPER_NUM_STYLE_PREFIX = "WWNum"
_STYLE_FAMILIES = ("ParagraphStyles", "CharacterStyles", "FrameStyles", "PageStyles", "NumberingStyles")
# Rounding of up to 2 units (1/100 mm) on untouched style lengths (e.g. margin 100 -> 101,
# border width 5 -> 7) was seen on saved copies of real Word files whose edits did not touch
# the style. This tolerance applies only to saved copies, never to the open document. The tuple
# layouts indexed in _style_prop_equal_for_save come from _plain in tests/writer/roundtrip.py:530.
_STYLE_LENGTH_TOLERANCE = 2
_STYLE_LENGTH_PROPS = frozenset({
    "CharKerning",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
    "HoriOrientPosition",
    "VertOrientPosition",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "GutterMargin",
    "Width",
    "Height",
    "BorderDistance",
    "TopBorderDistance",
    "BottomBorderDistance",
    "LeftBorderDistance",
    "RightBorderDistance",
    "HeaderHeight",
    "HeaderBodyDistance",
    "HeaderLeftMargin",
    "HeaderRightMargin",
    "FooterHeight",
    "FooterBodyDistance",
    "FooterLeftMargin",
    "FooterRightMargin",
    "FootnoteHeight",
    "AutomaticDistance",
    "SeparatorLineWidth",
    "IndentAt",
    "FirstLineIndent",
    "ListtabStopPosition",
})
_STYLE_BORDER_PROPS = frozenset({
    "TopBorder",
    "BottomBorder",
    "LeftBorder",
    "RightBorder",
    "CharTopBorder",
    "CharBottomBorder",
    "CharLeftBorder",
    "CharRightBorder",
})
_SAVE_MARKER_RE = re.compile(r"\x00[^\x00]*\x00")
_SAVE_WORD_RE = re.compile(r"\w+")
_LINE_END_WS_RE = re.compile(r"[ \t]+(?=\r?\n|$)")
_DIGITS_RE = re.compile(r"\d+")
_LOWER_RE = re.compile(r"[a-z]+")
_UPPER_RE = re.compile(r"[A-Z]+")


@dataclass(frozen=True)
class DocObjectSplit:
    """Document objects partitioned into body-level lists and per-header/footer regions."""

    frame_locs: dict[str, tuple[str, str]] = field(default_factory=dict)
    graphic_locs: dict[str, tuple[str, str]] = field(default_factory=dict)
    embedded_locs: dict[str, tuple[str, str]] = field(default_factory=dict)
    body_shapes: tuple[dict[str, Any], ...] = ()
    hf_shapes: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)


@dataclass(frozen=True)
class AnchorBlocks:
    """Inclusive body-block index spans ``(lo, hi)`` overlapped by each bookmark and each comment."""

    bookmarks: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    comments: list[tuple[int, int] | None] = field(default_factory=list)


EMPTY_DOC_OBJECTS = DocObjectSplit()
EMPTY_ANCHORS = AnchorBlocks()


def _is_dynamic_field(services: Sequence[str], kprops: Sequence[tuple[str, Any]] = ()) -> bool:
    if ("IsFixed", True) in kprops:
        return False
    return bool(_DYNAMIC_FIELDS.intersection(services))


def _list_label_shape(label: str) -> str:
    """Collapse counter digits and letters to their class so renumbering passes while numbering-type switches fail."""
    if not label:
        return ""
    shape = _DIGITS_RE.sub("1", label)
    shape = _LOWER_RE.sub("a", shape)
    return _UPPER_RE.sub("A", shape)


def _para_has_dynamic_tokens(raw_runs: Sequence[tuple[Any, ...]]) -> bool:
    for run in raw_runs:
        if run[0] == "Footnote":
            return True
        if run[0] == "TextField" and _is_dynamic_field(run[1], run[3]):
            return True
    return False


def _rebuilt_para_text(raw_runs: Sequence[tuple[Any, ...]]) -> str:
    """Paragraph text with dynamic field values and shifting footnote numbers replaced by stable markers."""
    chunks: list[str] = []
    for run in raw_runs:
        kind = run[0]
        if kind == "text":
            chunks.append(run[2])
        elif kind == "Footnote":
            chunks.append("\x00fn\x00")
        elif kind == "TextField":
            if _is_dynamic_field(run[1], run[3]):
                chunks.append(f"\x00field:{','.join(run[1])}\x00")
            else:
                chunks.append(run[2])
        elif kind not in ("Ruby", "object", "Annotation", "AnnotationEnd"):
            chunks.append(run[1])
    return "".join(chunks).replace("\xa0", " ").rstrip(" \t")


def _paragraphs_in(items: Sequence[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Every paragraph of *items*, including those in table cells."""
    for item in items:
        if "table" not in item:
            yield item
            continue
        for _cname, _ctext, _cprops, cell_els in item["cells"]:
            yield from _paragraphs_in(cell_els)


def _mask_field_results(marked: str, blocks: Sequence[dict[str, Any]]) -> str:
    """*marked*, text a comment or bookmark covers in *blocks*, with each dynamic field result replaced by a marker.

    A page number follows the layout, so the covered text changes when its paragraph moves to another page.
    """
    paragraphs: list[tuple[str, set[int], list[tuple[int, int, str]]]] = []
    for para in _paragraphs_in(blocks):
        shown = ""
        # Where a range bookmark or comment starts in *shown*.
        starts: set[int] = set()
        fields: list[tuple[int, int, str]] = []
        for run in para["runs"]:
            if run[0] == "text":
                shown += run[2]
            elif run[0] == "Footnote":
                shown += run[1]
            elif run[0] == "Annotation" or (run[0] == "Bookmark" and run[2]):
                starts.add(len(shown))
            elif run[0] == "TextField":
                if _is_dynamic_field(run[1], run[3]):
                    fields.append((len(shown), len(shown) + len(run[2]), f"\x00field:{','.join(run[1])}\x00"))
                shown += run[2]
        paragraphs.append((shown, starts, fields))
    if not any(fields for _shown, _starts, fields in paragraphs):
        return marked
    lines = marked.split("\n")
    for idx, line in enumerate(lines):
        if not line:
            continue
        hits = [
            # The same characters can occur twice: the mark's are those where it starts, and every
            # later line of it starts its paragraph.
            (match.start() not in (starts if idx == 0 else {0}), not fields, match.start(), fields)
            for shown, starts, fields in paragraphs
            for match in re.finditer(f"(?={re.escape(line)})", shown)
        ]
        if not hits:
            continue
        _elsewhere, _plain, start, fields = min(hits, key=lambda hit: hit[:2])
        end = start + len(line)
        # From the right, so the positions of the fields still to replace do not move.
        for lo, hi, marker in reversed(fields):
            if lo < end and hi > start:
                line = line[: max(lo - start, 0)] + marker + line[hi - start :]
        lines[idx] = line
    return "\n".join(lines)


def _mask_marked_fields(raw: dict[str, Any], anchors: AnchorBlocks) -> None:
    """Apply ``_mask_field_results`` to the covered text of every bookmark and comment of *raw*."""
    for name, span in anchors.bookmarks.items():
        if span is not None:
            is_range, marked = raw["bookmarks"][name]
            raw["bookmarks"][name] = (is_range, _mask_field_results(marked, raw["body"][span[0] : span[1] + 1]))
    for idx, span in enumerate(anchors.comments):
        if span is not None:
            author, content, parent, resolved, marked, is_range = raw["comments"][idx]
            marked = _mask_field_results(marked, raw["body"][span[0] : span[1] + 1])
            raw["comments"][idx] = (author, content, parent, resolved, marked, is_range)


def _norm_runs(
    vis_runs: Sequence[tuple[Any, ...]],
    raw_runs: Sequence[tuple[Any, ...]],
) -> list[tuple[Any, ...]]:
    """Normalise visible runs: attach raw field properties, mask dynamic field text, drop footnote labels and comments."""
    raw_fields = iter(r for r in raw_runs if r[0] == "TextField")
    out: list[tuple[Any, ...]] = []
    for run in vis_runs:
        kind = run[0]
        if kind in _COMMENT_PORTIONS:
            continue
        if kind == "text":
            if out and out[-1][:2] == ("text", run[1]):
                out[-1] = ("text", run[1], out[-1][2] + run[2])
            else:
                out.append(run)
        elif kind == "TextField":
            raw_field = next(raw_fields)
            services, shown, kprops = run[1], run[2], raw_field[3]
            out.append(("TextField", services, None if _is_dynamic_field(services, kprops) else shown, kprops))
        elif kind == "Footnote":
            out.append(("Footnote", run[2]))
        else:
            out.append(run)
    return out


def _clean_page_desc(pdesc: Any, poffset: Any = None) -> tuple[str | None, int | None]:
    name = pdesc if isinstance(pdesc, str) and pdesc else None
    offset = poffset if (name is not None and isinstance(poffset, int) and poffset) else None
    return name, offset


def _norm_elements(
    raw_els: Sequence[dict[str, Any]],
    vis_els: Sequence[dict[str, Any]],
    *,
    is_body_root: bool = False,
    dedup_anchored: bool = False,
) -> tuple[list[dict[str, Any]], tuple[str | None, int | None]]:
    out: list[dict[str, Any]] = []
    first_desc: tuple[str | None, int | None] = (None, None)
    for idx, (raw_item, vis_item) in enumerate(zip(raw_els, vis_els)):
        if "table" in raw_item:
            tbl = dict(vis_item)
            tbl["table_name"] = raw_item["table"]
            tbl["KeepTogether"] = raw_item["KeepTogether"]
            tbl["Split"] = raw_item["Split"]
            tbl["row_props"] = raw_item["row_props"]
            pdesc, _unused = _clean_page_desc(tbl.get("PageDescName"))
            if is_body_root and idx == 0:
                first_desc = (pdesc, None)
                pdesc = None
            tbl["PageDescName"] = pdesc
            tbl["cells"] = [
                (
                    cname,
                    # visible() drops formula because a formula cell shows its value; keep it so
                    # table_manage_structure can check that formulas still refer to cells.
                    {**cprops, "formula": _rc.get("formula", "")},
                    _norm_elements(r_cell_els, v_cell_els, dedup_anchored=dedup_anchored)[0],
                )
                for (_rn, _rt, _rc, r_cell_els), (cname, cprops, v_cell_els) in zip(raw_item["cells"], vis_item["cells"])
            ]
            out.append(tbl)
            continue

        para = dict(vis_item)
        # visible() maps nbsp to a space; keep the raw character so an nbsp insert can be checked.
        if "\xa0" in raw_item["text"]:
            para["text"] = raw_item["text"].rstrip(" \t")
        para["ParaStyleName"] = raw_item["ParaStyleName"]
        para["NumberingStyleName"] = raw_item["NumberingStyleName"]
        para["NumberingLevel"] = raw_item["NumberingLevel"]
        para["ListLabelString"] = _list_label_shape(raw_item["ListLabelString"])
        pdesc, poffset = _clean_page_desc(para.get("PageDescName"), para.get("PageNumberOffset"))
        if is_body_root and idx == 0:
            first_desc = (pdesc, poffset)
            pdesc, poffset = None, None
        para["PageDescName"] = pdesc
        para["PageNumberOffset"] = poffset
        if _para_has_dynamic_tokens(raw_item["runs"]):
            para["text"] = _rebuilt_para_text(raw_item["runs"])
        para["runs"] = _norm_runs(vis_item["runs"], raw_item["runs"])
        # Reading a chart changes its width a little, which ``_absorb_chart_drift`` allows on the embedded entry.
        para["anchored"] = [
            (*obj[:2], None, *obj[3:]) if obj[0] == "ole" and obj[-1].upper() == CHART_CLSID else obj
            for obj in para["anchored"]
        ]
        if dedup_anchored:
            para["anchored"] = sorted(set(para["anchored"]), key=repr)
        out.append(para)
    return out, first_desc


def _collect_table_names(elements: Sequence[dict[str, Any]], out: dict[str, Any], value: Any) -> None:
    """Map every table name in *elements* (including nested tables) to its first-seen *value*."""
    for item in elements:
        if "table" in item:
            out.setdefault(item["table"], value)
            for _cname, _ctext, _cprops, cell_els in item["cells"]:
                _collect_table_names(cell_els, out, value)


def dedup_hf_shapes(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse per-page unnamed header/footer shape copies ignoring raw ``ZOrder``."""
    unique: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for entry in entries:
        key = repr({k: v for k, v in entry.items() if k != "ZOrder"})
        if key not in seen_keys:
            seen_keys.add(key)
            unique.append(entry)
    return unique


def _split_doc_objects(doc: Any, raw: dict[str, Any], parts: SnapshotParts) -> DocObjectSplit:
    """Classify frames, graphics, embedded objects, and draw shapes by their anchor part (header/footer vs body)."""
    styles = doc.getStyleFamilies().getByName("PageStyles")
    regions = dict(parts.regions)
    # A style can be in use without being one the snapshot followed from the body.
    for sname, page_props in raw["styles"]["PageStyles"].items():
        if sname in raw["page_styles"]:
            continue
        style = styles.getByName(sname)
        if style.isInUse():
            regions.update(header_footer_texts(style, sname, page_props))
    # HeaderText/FooterText come before First/Left, so shared headers map to one region key.
    hf_texts = [("header" if "/Header" in key else "footer", key, region) for key, region in regions.items()]

    table_regions: dict[str, tuple[str, str]] = {}
    for region_key, raw_reg_els in raw["page_regions"].items():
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

    def locate_named(coll: Any, items: Sequence[tuple[Any, ...]]) -> dict[str, tuple[str, str]]:
        return {
            item[0]: loc
            for item in items
            if (loc := locate(coll.getByName(item[0]).getAnchor())) is not None
        }

    body_shapes_list: list[dict[str, Any]] = []
    hf_named_shapes: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    hf_unnamed_shapes: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for shp, name, entry in parts.shapes:
        shp_type = entry["type"]
        loc = locate(shp.getAnchor())
        if loc is None:
            body_shapes_list.append(entry)
            continue
        # frame_locs, graphic_locs, and embedded_locs already record header/footer frames, pictures,
        # and embedded objects by name; DrawPage only lists FrameShape copies once a page renders that header.
        if shp_type == "FrameShape":
            continue
        if name:
            # LibreOffice lists header/footer draw shapes once per page; SwDrawVirtObj copies
            # return empty text and 0 RotateAngle while the master shape carries the real values.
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

    return DocObjectSplit(
        frame_locs=locate_named(doc.getTextFrames(), raw["frames"]),
        graphic_locs=locate_named(doc.getGraphicObjects(), raw["graphics"]),
        embedded_locs=locate_named(doc.getEmbeddedObjects(), raw["embedded"]),
        body_shapes=rank_shape_zorders(body_shapes_list),
        hf_shapes=hf_shapes,
    )


def _collect_anchor_blocks(doc: Any, raw: dict[str, Any], parts: SnapshotParts) -> AnchorBlocks:
    """Map each bookmark and each sorted comment to the inclusive body-block index span it overlaps."""
    if not raw["bookmarks"] and not raw["comments"]:
        return EMPTY_ANCHORS

    body_table_blocks: dict[str, int] = {}
    for idx, item in enumerate(raw["body"]):
        if "table" in item:
            _collect_table_names([item], body_table_blocks, idx)

    body_text = doc.getText()
    block_count = len(parts.body)
    para_items = [
        (idx, el) for idx, (item, el) in enumerate(zip(raw["body"], parts.body, strict=True)) if "table" not in item
    ]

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
        # SwXText::compareRegionStarts (sw/source/core/unocore/unotext.cxx:ComparePositions)
        # returns +1 when arg1 < arg2, 0 when equal, -1 when arg1 > arg2.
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

    bm_coll = doc.getBookmarks()
    bm_spans: dict[str, tuple[int, int] | None] = {
        name: anchor_span(bm_coll.getByName(name).getAnchor()) for name in raw["bookmarks"]
    }

    return AnchorBlocks(
        bookmarks=bm_spans,
        comments=[anchor_span(fld.getAnchor()) for _comment, fld in parts.comments],
    )


def _collect_region_heights(raw: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """Record ``(HeaderHeight, FooterHeight)`` for enabled headers/footers on each snapped page style."""
    return {
        sname: (
            int(ps["HeaderHeight"] or 0) if ps["HeaderIsOn"] is True else 0,
            int(ps["FooterHeight"] or 0) if ps["FooterIsOn"] is True else 0,
        )
        for sname, ps in raw["page_styles"].items()
    }


def _starts_empty(item: Mapping[str, Any]) -> bool:
    """True when ``apply_content`` at the beginning writes into raw first block *item* instead of adding one.

    An at-character object takes no character either, so the cursor is still at both ends of its paragraph.
    """
    return (
        "table" not in item
        and item["text"] == ""
        and all(
            run[0] in _START_EMPTY_PORTIONS or (run[0] == "object" and run[3] == "AT_CHARACTER")
            for run in item["runs"]
        )
    )


def _ends_empty(item: Mapping[str, Any]) -> bool:
    """True when ``apply_content`` at the end writes into raw last block *item* instead of adding one."""
    return "table" not in item and item["text"] == "" and all(run[0] in _END_EMPTY_PORTIONS for run in item["runs"])


def _header_table_kind(table: Mapping[str, Any]) -> HeaderTableKind:
    """How ``page_set_header_footer_text`` treats raw header table *table* when Track Changes is off.

    ``unpreservable`` (nested table, or value or formula cell) is refused whatever replaces it
    (``_refuse_unpreservable_tables``, plugin/writer/html_replace.py). ``formatted`` is refused when the
    table count or shape changes, and mirrors ``table_has_formatting`` (plugin/writer/edit_locks.py) or any
    visible cell border (``_table_has_visible_border``, plugin/writer/html_replace.py).
    """
    cells = table["cells"]
    if any(
        cprops["ctype"] in ("VALUE", "FORMULA") or any("table" in el for el in els)
        for _name, _text, cprops, els in cells
    ):
        return "unpreservable"
    if (
        table["RepeatHeadline"]
        or table["HeaderRowCount"] > 0
        or table["TableTemplateName"]
        or table["BackColor"] != -1
        or table["KeepTogether"]
        or not table["Split"]
        or table["HoriOrient"] not in _PLAIN_TABLE_HORI_ORIENT
        or any(table[m] > 0 for m in ("TopMargin", "BottomMargin", "LeftMargin", "RightMargin"))
        or len(table["cell_names"]) != table["rows"] * table["cols"]
    ):
        return "formatted"
    for _name, _text, cprops, els in cells:
        # A border line is (Color, InnerLineWidth, OuterLineWidth, ...).
        if (
            cprops["BackColor"] != -1
            or any(cprops[b][1] > 0 or cprops[b][2] > 0 for b in _CELL_BORDER_PROPS)
            or any(
                el["ParaStyleName"] not in _PLAIN_CELL_STYLES or el["ParaAdjust"] not in _PLAIN_CELL_ADJUST
                for el in els
            )
        ):
            return "formatted"
    return "plain"


def normalise_raw_snapshot(
    raw: dict[str, Any],
    vis: dict[str, Any],
    doc_objects: DocObjectSplit,
    *,
    anchor_blocks: AnchorBlocks = EMPTY_ANCHORS,
    region_heights: dict[str, tuple[int, int]] | None = None,
    index_child_sections: frozenset[str] = frozenset(),
) -> WriterSnap:
    """Build a Writer edit-check snapshot from ``roundtrip.snapshot`` and ``roundtrip.visible``."""
    body, first_block_desc = _norm_elements(raw["body"], vis["body"], is_body_root=True)
    first_style = first_block_desc[0] or raw["first_page_style"] or "Standard"
    first_offset = first_block_desc[1]

    page_styles = raw["page_styles"]
    header_regions: dict[str, list[dict[str, Any]]] = {}
    footer_regions: dict[str, list[dict[str, Any]]] = {}
    for region_key, raw_reg_els in raw["page_regions"].items():
        norm_reg, _unused = _norm_elements(raw_reg_els, vis["page_regions"][region_key], dedup_anchored=True)
        if "/Header" in region_key:
            header_regions[region_key] = norm_reg
        else:
            footer_regions[region_key] = norm_reg

    notes = [
        (kind, label, _norm_elements(r_els, v_els)[0])
        for (kind, label, r_els), (_vk, _vl, v_els) in zip(raw["notes"], vis["notes"])
    ]

    hf_objs: dict[str, dict[str, list[Any]]] = {"header": {}, "footer": {}}

    def _partition(
        items: Sequence[tuple[str, Any]],
        locs: dict[str, tuple[str, str]],
        kind: str,
    ) -> list[Any]:
        body_out: list[Any] = []
        for name, val in items:
            loc = locs.get(name)
            if loc is None:
                body_out.append(val)
            else:
                hf_objs[loc[0]].setdefault(loc[1], []).append((kind, val))
        return sorted(body_out, key=repr)

    # Project each frame directly from its own raw elements because visible() sorts frames by content.
    frame_pairs = [
        (name, (anchor, props, _norm_elements(r_els, visible_elements(r_els))[0]))
        for name, anchor, props, r_els in raw["frames"]
    ]
    frames = _partition(frame_pairs, doc_objects.frame_locs, "frame")
    graphics = _partition([(g[0], g[1:]) for g in raw["graphics"]], doc_objects.graphic_locs, "graphic")
    embedded = _partition([(e[0], e[1:]) for e in raw["embedded"]], doc_objects.embedded_locs, "embedded")
    for (part_name, region_key), shp_entries in doc_objects.hf_shapes.items():
        hf_objs[part_name].setdefault(region_key, []).extend(("shape", s) for s in shp_entries)
    shapes = doc_objects.body_shapes

    header_objects = {k: tuple(sorted(v, key=repr)) for k, v in hf_objs["header"].items() if v}
    footer_objects = {k: tuple(sorted(v, key=repr)) for k, v in hf_objs["footer"].items() if v}

    parts: dict[str, Any] = {
        "header": {
            "on": {s: ps["HeaderIsOn"] for s, ps in page_styles.items()},
            "props": {
                s: {
                    **{p: ps[p] for p in _HEADER_PAGE_PROPS if p in ps and p != "HeaderIsOn"},
                    "FirstIsShared": ps.get("FirstIsShared") if ps.get("HeaderIsOn") else None,
                }
                for s, ps in page_styles.items()
            },
            "regions": header_regions,
            "objects": header_objects,
        },
        "footer": {
            "on": {s: ps["FooterIsOn"] for s, ps in page_styles.items()},
            "props": {
                s: {
                    **{p: ps[p] for p in _FOOTER_PAGE_PROPS if p in ps and p != "FooterIsOn"},
                    "FirstIsShared": ps.get("FirstIsShared") if ps.get("FooterIsOn") else None,
                }
                for s, ps in page_styles.items()
            },
            "regions": footer_regions,
            "objects": footer_objects,
        },
        "page": {
            "first": (first_style, first_offset),
            "styles": {
                s: {p: v for p, v in ps.items() if p not in _HEADER_FOOTER_PAGE_PROPS}
                for s, ps in page_styles.items()
            },
        },
        "notes": notes,
        "note_settings": raw["note_settings"],
        "comments": raw["comments"],
        "bookmarks": raw["bookmarks"],
        "sections": sorted(raw["sections"].values(), key=repr),
        "frames": frames,
        "graphics": graphics,
        "embedded": embedded,
        "shapes": shapes,
        "indexes": vis["indexes"],
        "styles": {
            **raw["styles"],
            "PageStyles": {
                name: ps
                for name, ps in raw["styles"]["PageStyles"].items()
                if name not in page_styles
            },
        },
        "document": raw["document"],
        "redlines": raw["redlines"],
    }
    # ContentIndex creates both "<name>" and "<name>_Head" (for its title) in doc.getTextSections().
    index_section_names = {
        sname
        for name, _svc in raw.get("indexes", ())
        for sname in (name, f"{name}_Head")
    }

    def _raw_block_section(item: dict[str, Any]) -> str | None:
        sec_name: str | None = None
        if "table" in item:
            for _cname, _ctext, _cprops, cell_els in item["cells"]:
                for cell_el in cell_els:
                    if "table" not in cell_el and cell_el.get("section"):
                        sec_name = cell_el["section"]
                        break
                if sec_name:
                    break
        else:
            sec_name = item.get("section")
        if sec_name and (sec_name in index_section_names or sec_name in index_child_sections):
            return "<index>"
        return sec_name

    body_sections = tuple(_raw_block_section(item) for item in raw["body"])
    header_table_kinds = {
        region_key: tuple(_header_table_kind(item) for item in els if "table" in item)
        for region_key, els in raw["page_regions"].items()
        if "/Header" in region_key
    }
    index_section_count = sum(1 for sname in raw["sections"] if sname in index_section_names)

    return {
        "body": body,
        "body_sections": body_sections,
        "body_starts_empty": _starts_empty(raw["body"][0]),
        "body_ends_empty": _ends_empty(raw["body"][-1]),
        "header_table_kinds": header_table_kinds,
        "index_section_count": index_section_count,
        "first_page_style": first_style,
        "parts": parts,
        "anchor_blocks": anchor_blocks,
        "region_heights": {} if region_heights is None else region_heights,
    }


def _index_child_sections(doc: Any) -> frozenset[str]:
    """Names of the sections inside a document index's section.

    After a .docx reload the title of a table of contents sits in such a child section, not in ``<name>_Head``.
    """
    index_names = set(doc.getDocumentIndexes().getElementNames())
    if not index_names:
        return frozenset()
    out: set[str] = set()
    sections = doc.getTextSections()
    for name in sections.getElementNames():
        parent = sections.getByName(name).getParentSection()
        while parent is not None:
            if parent.getName() in index_names:
                out.add(name)
                break
            parent = parent.getParentSection()
    return frozenset(out)


# Says whether the thing anchored at its first argument is left out of a snapshot.
_Drop = Callable[[Any, SnapshotParts], bool]


def _leave_out(doc: Any, raw: dict[str, Any], parts: SnapshotParts, drop: _Drop) -> None:
    """Remove from *raw* and *parts* every anchored object that *drop* names."""

    def kept(coll: Any, items: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        return [item for item in items if not drop(coll.getByName(item[0]).getAnchor(), parts)]

    raw["frames"] = kept(doc.getTextFrames(), raw["frames"])
    raw["graphics"] = kept(doc.getGraphicObjects(), raw["graphics"])
    raw["embedded"] = kept(doc.getEmbeddedObjects(), raw["embedded"])
    bookmarks = doc.getBookmarks()
    raw["bookmarks"] = {
        name: value for name, value in raw["bookmarks"].items() if not drop(bookmarks.getByName(name).getAnchor(), parts)
    }
    parts.comments = [(comment, fld) for comment, fld in parts.comments if not drop(fld.getAnchor(), parts)]
    raw["comments"] = [comment for comment, _fld in parts.comments]
    # ``snapshot`` lists every footnote, then every endnote.
    note_objects = [
        coll.getByIndex(idx) for coll in (doc.getFootnotes(), doc.getEndnotes()) for idx in range(coll.getCount())
    ]
    raw["notes"] = [n for n, obj in zip(raw["notes"], note_objects, strict=True) if not drop(obj.getAnchor(), parts)]
    parts.shapes = [entry for entry in parts.shapes if not drop(entry[0].getAnchor(), parts)]


def _anchored_in_cells(doc: Any, table_name: str, cell_names: Sequence[str]) -> _Drop:
    """A ``_leave_out`` test for what sits in *cell_names* of table *table_name*, nested tables included."""
    cells: set[tuple[str, str]] = set()

    def add(table: Any, names: Sequence[str]) -> None:
        for name in names:
            cells.add((table.getName(), name))
            for el in iter_elements(table.getCellByName(name).createEnumeration()):
                if el.supportsService("com.sun.star.text.TextTable"):
                    add(el, el.getCellNames())

    add(doc.getTextTables().getByName(table_name), cell_names)

    def inside(anchor: Any, parts: SnapshotParts) -> bool:
        # An object anchored to a page has no anchor range (``SwXFrame::getSwAnchor``, unoframe.cxx).
        if anchor is None:
            return False
        text = anchor.getText()
        if text is None:
            return False
        impl = text.getImplementationName()
        if impl == "SwXCell":
            cursor = text.createTextCursorByRange(anchor.getStart())
            cell = cursor.getPropertyValue("Cell").getPropertyValue("CellName")
            return (cursor.getPropertyValue("TextTable").getName(), cell) in cells
        if impl == "SwXTextFrame":
            frame = text.createTextCursorByRange(anchor.getStart()).getPropertyValue("TextFrame")
            return frame is not None and inside(frame.getAnchor(), parts)
        if impl == "SwXFootnote":  # Footnote and endnote texts; the note goes where its anchor goes.
            return inside(text.getAnchor(), parts)
        return False

    return inside


def writer_snapshot(doc: Any, drop: _Drop | None = None, *, styles: bool = True) -> WriterSnap:
    """Take a Writer snapshot normalised against layout, numbering, and multi-page header false alarms.

    With *drop*, the anchored objects it names are left out. ``styles=False`` leaves out the style
    definitions, which take most of the time. An object in the header or footer of a page style that
    is in use but not reached from the body is then not put in that header or footer, because the
    definitions are how such a style is found.
    """
    # Inside soffice no layout runs between two calls, so an added or deleted picture, formula or
    # table is not yet on (or off) the draw page. Reading the view's PageCount runs CalcLayout
    # first (SwXTextView::getPropertyValue, sw/source/uibase/uno/unotxvw.cxx). object_snapshot
    # relies on the same read for shape positions.
    doc.getCurrentController().getPropertyValue("PageCount")
    parts = SnapshotParts()
    # ``visible`` drops each cell's plain content, so it is not read.
    raw = snapshot(doc, styles=styles, cell_content=False, parts=parts)
    if not styles:
        raw["styles"] = {family: {} for family in _STYLE_FAMILIES}
    if drop is not None:
        _leave_out(doc, raw, parts, drop)
    anchor_blocks = _collect_anchor_blocks(doc, raw, parts)
    _mask_marked_fields(raw, anchor_blocks)
    snap = normalise_raw_snapshot(
        raw,
        visible(raw),
        _split_doc_objects(doc, raw, parts),
        anchor_blocks=anchor_blocks,
        region_heights=_collect_region_heights(raw),
        index_child_sections=_index_child_sections(doc),
    )
    snap["parts"]["char_styles"] = _collect_char_styles(doc)
    snap["parts"]["formulas"] = _collect_formulas(doc)
    snap["parts"]["index_marks"] = _collect_index_marks(doc)
    snap["parts"]["section_names"] = _collect_section_names(doc)
    snap["parts"]["index_list"] = _collect_index_list(doc)
    snap["parts"]["watermarks"] = _collect_watermarks(doc)
    _record_conditional_style_rules(doc, snap)
    # The frames, pictures and embedded objects by name, for the object checks in object_snapshot.py.
    snap["object_records"] = {
        **{name: (anchor, props, _norm_elements(els, visible_elements(els))[0]) for name, anchor, props, els in raw["frames"]},
        **{entry[0]: entry[1:] for key in ("graphics", "embedded") for entry in raw[key]},
    }
    return snap


# .docx reload maps Hyperlink / FollowedHyperlink onto these pool styles
# (sw/source/writerfilter/dmapper/StyleSheetTable.cxx:1779-1780); the live fixture leaves CharStyleName empty.
_AUTO_CHAR_STYLES = frozenset({"Internet link", "Visited Internet Link"})


def _collect_char_styles(doc: Any) -> tuple[tuple[str, str, str], ...]:
    """Record applied character style names on body text portions, keyed by paragraph and run text."""
    found: list[tuple[str, str, str]] = []
    for element in body_elements(doc.getText()):
        if not element.supportsService("com.sun.star.text.Paragraph"):
            continue
        para_text = element.getString()
        portions = element.createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") != "Text":
                continue
            style = portion.getPropertyValue("CharStyleName")
            if style and style not in _AUTO_CHAR_STYLES:
                found.append((para_text, portion.getString(), style))
    return tuple(found)


def _collect_formulas(doc: Any) -> tuple[str, ...]:
    """Record ``Formula`` source from embedded objects that support FormulaProperties.

    ``getEmbeddedObject()`` can be ``None`` for an object whose model is not loaded
    (``sw/source/core/unocore/unoframe.cxx:3456-3460``).
    """
    found: list[str] = []
    embeds = doc.getEmbeddedObjects()
    for name in embeds.getElementNames():
        inner = embeds.getByName(name).getEmbeddedObject()
        if inner is None:
            continue
        if inner.supportsService("com.sun.star.formula.FormulaProperties"):
            found.append(str(inner.Formula))
    return tuple(sorted(found))


def _collect_index_marks(doc: Any) -> tuple[tuple[int, str, str], ...]:
    """Record every body index mark as (body block index, paragraph text, mark entry text).

    A mark has no visible text, so ``visible`` drops it and only this part shows one added or lost.
    """
    found: list[tuple[int, str, str]] = []
    for index, element in enumerate(body_elements(doc.getText())):
        if not element.supportsService("com.sun.star.text.Paragraph"):
            continue
        portions = element.createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") != "DocumentIndexMark":
                continue
            # A spanning mark yields a start and an end portion; a point mark yields one that is collapsed.
            if portion.getPropertyValue("IsStart") or portion.getPropertyValue("IsCollapsed"):
                mark = portion.getPropertyValue("DocumentIndexMark")
                found.append((index, element.getString(), mark.getMarkEntry()))
    return tuple(found)


def _collect_section_names(doc: Any) -> dict[str, dict[str, bool]]:
    """Map each section name to its password, protection and visibility state."""
    sections = doc.getTextSections()
    out: dict[str, dict[str, bool]] = {}
    for name in sections.getElementNames():
        section = sections.getByName(name)
        out[name] = {
            # The section property snapshot leaves the password out.
            "password": bool(section.getPropertyValue("ProtectionKey")),
            "protected": section.getPropertyValue("IsProtected"),
            "visible": section.getPropertyValue("IsVisible"),
        }
    return out


def _collect_index_list(doc: Any) -> tuple[tuple[str, str], ...]:
    """Record each document index as (``index_create`` kind, title), in document collection order."""
    indexes = doc.getDocumentIndexes()
    return tuple(
        (index_kind_from_uno(index), index.getPropertyValue("Title"))
        for index in (indexes.getByIndex(i) for i in range(indexes.getCount()))
    )


def _collect_watermarks(doc: Any) -> tuple[str, ...]:
    """Texts of the text-watermark shapes, which LibreOffice recognises by their name."""
    page = doc.getDrawPage()
    texts = set()
    for i in range(page.getCount()):
        shape = page.getByIndex(i)
        # The copies a header shows on later pages have no text of their own.
        if shape.getName().startswith(TEXT_WATERMARK_PREFIX) and shape.getString():
            texts.add(shape.getString())
    return tuple(sorted(texts))


def _record_conditional_style_rules(doc: Any, snap: WriterSnap) -> None:
    """Store non-empty ``ParaStyleConditions`` on paragraph styles that support them.

    ``com.sun.star.style.Style`` documents ``ParaStyleConditions`` as a sequence of
    ``NamedValue`` (``offapi/com/sun/star/style/Style.idl``). The rules stay inside the
    style entry because ``.docx`` cannot store conditional styles.
    """
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    styles = snap["parts"]["styles"]["ParagraphStyles"]
    for name, entry in styles.items():
        style = fam.getByName(name)
        if not style.supportsService("com.sun.star.style.ConditionalParagraphStyle"):
            continue
        rules = style.getPropertyValue("ParaStyleConditions")
        entry["conditions"] = tuple((rule.Name, rule.Value) for rule in rules if rule.Value)


_STYLE_IMPORT_PATH: list[str] = []


def _find_phrase(doc: Any, phrase: str) -> Any:
    sd = doc.createSearchDescriptor()
    sd.SearchString = phrase
    sd.SearchCaseSensitive = True
    return doc.findFirst(sd)


def _select_view_phrase(doc: Any, phrase: str, *, caret: bool = False, after: bool = False) -> bool:
    """Select *phrase* in the view, or place a caret at its start (or end when *after*)."""
    found = _find_phrase(doc, phrase)
    if found is None:
        return False
    view_cursor = doc.getCurrentController().getViewCursor()
    if caret:
        view_cursor.gotoRange(found.getEnd() if after else found.getStart(), False)
        return True
    view_cursor.gotoRange(found.getStart(), False)
    view_cursor.gotoRange(found.getEnd(), True)
    return True


def _select_span(doc: Any, start_phrase: str, end_phrase: str) -> bool:
    """Select from the middle of *start_phrase* through the middle of *end_phrase*."""
    start = _find_phrase(doc, start_phrase)
    end = _find_phrase(doc, end_phrase)
    if start is None or end is None:
        return False
    view_cursor = doc.getCurrentController().getViewCursor()
    start_mid = start.getText().createTextCursorByRange(start.getStart())
    start_mid.goRight(max(1, len(start_phrase) // 2), False)
    end_mid = end.getText().createTextCursorByRange(end.getStart())
    end_mid.goRight(max(1, len(end_phrase) // 2), False)
    view_cursor.gotoRange(start_mid.getStart(), False)
    view_cursor.gotoRange(end_mid.getStart(), True)
    return True


def _select_empty_paragraph(doc: Any) -> bool:
    """Place the caret in the last empty body paragraph."""
    paras = body_paragraphs(doc.getText())
    for para in reversed(paras):
        if not para.getString():
            doc.getCurrentController().getViewCursor().gotoRange(para.getStart(), False)
            return True
    return False


def _select_graphic(doc: Any, name: str) -> bool:
    graphics = doc.getGraphicObjects()
    if not graphics.hasByName(name):
        return False
    anchor = graphics.getByName(name).getAnchor()
    view_cursor = doc.getCurrentController().getViewCursor()
    # Select the picture itself; a caret beside it does not count as a selected inline picture.
    view_cursor.gotoRange(anchor.getStart(), False)
    view_cursor.gotoRange(anchor.getEnd(), True)
    return True


def _ensure_style_import_source(ctx: Any) -> str:
    """Write a reusable .odt whose styles the import actions can load."""
    if _STYLE_IMPORT_PATH and os.path.isfile(_STYLE_IMPORT_PATH[0]):
        return _STYLE_IMPORT_PATH[0]
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    hidden = PropertyValue()
    hidden.Name = "Hidden"
    hidden.Value = True
    src = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden,))
    try:
        para = src.getStyleFamilies().getByName("ParagraphStyles")
        imported = src.createInstance("com.sun.star.style.ParagraphStyle")
        para.insertByName("AgentImported", imported)
        imported.setPropertyValue("CharWeight", 150.0)
        para.getByName("Heading 1").setPropertyValue("CharColor", 0x00AA00)
        chars = src.getStyleFamilies().getByName("CharacterStyles")
        if not chars.hasByName("AgentCharImported"):
            ch = src.createInstance("com.sun.star.style.CharacterStyle")
            chars.insertByName("AgentCharImported", ch)
            ch.setPropertyValue("CharWeight", 150.0)
        pages = src.getStyleFamilies().getByName("PageStyles")
        if not pages.hasByName("AgentPageImported"):
            pg = src.createInstance("com.sun.star.style.PageStyle")
            pages.insertByName("AgentPageImported", pg)
        frames = src.getStyleFamilies().getByName("FrameStyles")
        if not frames.hasByName("AgentFrameImported"):
            fr = src.createInstance("com.sun.star.style.FrameStyle")
            frames.insertByName("AgentFrameImported", fr)
        nums = src.getStyleFamilies().getByName("NumberingStyles")
        if not nums.hasByName("AgentListImported"):
            nm = src.createInstance("com.sun.star.style.NumberingStyle")
            nums.insertByName("AgentListImported", nm)
        fd, path = tempfile.mkstemp(suffix=".odt")
        os.close(fd)
        src.storeToURL(uno.systemPathToFileUrl(path), ())
    finally:
        TestingFactory.close_doc(src)
    previous = _STYLE_IMPORT_PATH[0] if _STYLE_IMPORT_PATH else ""
    if previous and previous != path and os.path.isfile(previous):
        os.remove(previous)
    _STYLE_IMPORT_PATH[:] = [path]
    return path


def _cleanup_style_import_source() -> None:
    if _STYLE_IMPORT_PATH and os.path.isfile(_STYLE_IMPORT_PATH[0]):
        os.remove(_STYLE_IMPORT_PATH[0])
        _STYLE_IMPORT_PATH.clear()


atexit.register(_cleanup_style_import_source)


def _own_color_chars(doc: Any) -> dict[int, frozenset[int]]:
    """Per body block index, the offsets into its plain text whose colour does not come from the paragraph style.

    Offsets count the characters of ``Text`` portions only, as the snapshot's ``text`` runs do.
    """
    out: dict[int, frozenset[int]] = {}
    for idx, el in enumerate(body_elements(doc.getText())):
        if not el.supportsService("com.sun.star.text.Paragraph"):
            continue
        whole = el.getPropertyState("CharColor").value == "DIRECT_VALUE"
        own: set[int] = set()
        offset = 0
        for portion in iter_elements(el.createEnumeration()):
            if portion.getPropertyValue("TextPortionType") != "Text":
                continue
            end = offset + len(portion.getString())
            if whole or portion.getPropertyState("CharColor").value == "DIRECT_VALUE" or portion.getPropertyValue("CharStyleName"):
                own.update(range(offset, end))
            offset = end
        if own:
            out[idx] = frozenset(own)
    return out


def writer_prepare_view(ctx: Any, doc: Any, snap: WriterSnap) -> WriterSnap:
    """Attach lazy readers to a shallow copy of *snap* for action makers.

    ``before_without_cells`` and ``before_without_header_bookmarks`` re-read the unedited document without what an edit
    is meant to delete, for ``Allowed.lost_before``.
    """
    cache: list[dict[str, Any]] = []

    def _get_content() -> dict[str, Any]:
        if not cache:
            cache.append(TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer"))
        return cache[0]

    view = dict(snap)
    view["get_content"] = _get_content
    view["select_phrase"] = lambda phrase, caret=False, after=False: _select_view_phrase(
        doc, phrase, caret=caret, after=after
    )
    view["select_span"] = lambda start, end: _select_span(doc, start, end)
    view["select_graphic"] = lambda name: _select_graphic(doc, name)
    view["select_empty"] = lambda: _select_empty_paragraph(doc)
    view["style_import_path"] = lambda: _ensure_style_import_source(ctx)
    view["logo_url"] = uno.systemPathToFileUrl(logo_32_path())
    view["read"] = lambda tool, args=None: TestingFactory.execute_tool(doc, ctx, tool, args or {}, doc_type="writer")
    view["own_color_chars"] = lambda: _own_color_chars(doc)
    view["before_without_cells"] = lambda table_name, cell_names: writer_snapshot(
        doc, _anchored_in_cells(doc, table_name, cell_names)
    )

    def _without_header_bookmarks(style: str) -> WriterSnap:
        page = doc.getStyleFamilies().getByName("PageStyles").getByName(style)
        header = page.getPropertyValue("HeaderText") if page.getPropertyValue("HeaderIsOn") else None
        bookmarks = doc.getBookmarks()
        kept = {
            name: value
            for name, value in snap["parts"]["bookmarks"].items()
            if header is None or not uno_same(bookmarks.getByName(name).getAnchor().getText(), header)
        }
        return {**snap, "parts": {**snap["parts"], "bookmarks": kept}}

    view["before_without_header_bookmarks"] = _without_header_bookmarks
    return view


def _block_text(block: dict[str, Any]) -> Any:
    if "cells" not in block:
        return block["text"]
    return ("table", tuple((cname, tuple(_block_text(e) for e in els)) for cname, _cprops, els in block["cells"]))


_BREAK_TRANSFER_KEYS = ("BreakType", "PageDescName")


def _took_break_from_following(
    added_block: dict[str, Any],
    before_next: dict[str, Any],
    after_next: dict[str, Any],
) -> bool:
    """True when *added_block* took BreakType/PageDescName from *before_next*, leaving *after_next* otherwise equal."""
    if before_next == after_next:
        return False
    if {k: v for k, v in before_next.items() if k not in _BREAK_TRANSFER_KEYS} != {
        k: v for k, v in after_next.items() if k not in _BREAK_TRANSFER_KEYS
    }:
        return False
    for key, empty_vals in (("BreakType", (None, "NONE")), ("PageDescName", (None, ""))):
        b_val = before_next.get(key)
        a_val = after_next.get(key)
        if b_val == a_val:
            continue
        if b_val in empty_vals or a_val not in empty_vals or added_block.get(key) != b_val:
            return False
    return True


def _body_fits(before: Sequence[dict[str, Any]], after: Sequence[dict[str, Any]], allowed: Allowed) -> bool:
    """True when *after* is reachable from *before* within ``(replaced, added, removed)`` block edits."""
    m, n = len(before), len(after)
    if not (m - allowed.removed <= n <= m + allowed.added):
        return False
    frontier: dict[tuple[int, int, int], int] = {(0, 0, 0): 0}
    limit = allowed.replaced + allowed.added + allowed.removed
    for total in range(limit + 1):
        layer = [(counts, idx) for counts, idx in frontier.items() if sum(counts) == total]
        for (r, a, d), i in layer:
            j = i + a - d
            while i < m and j < n and before[i] == after[j]:
                i += 1
                j += 1
            frontier[(r, a, d)] = i
            if i == m and j == n:
                return True
            if i < m and j < n and r < allowed.replaced:
                nxt = (r + 1, a, d)
                if i + 1 > frontier.get(nxt, -1):
                    frontier[nxt] = i + 1
            if j < n and a < allowed.added:
                nxt = (r, a + 1, d)
                if i > frontier.get(nxt, -1):
                    frontier[nxt] = i
                if i < m:
                    # Inserting before a block with a page break transfers BreakType/PageDescName onto the new block.
                    for k in range(1, allowed.added - a + 1):
                        if j + k < n and _took_break_from_following(after[j], before[i], after[j + k]):
                            nxt_k = (r, a + k, d)
                            if i + 1 > frontier.get(nxt_k, -1):
                                frontier[nxt_k] = i + 1
            if i < m and d < allowed.removed:
                nxt = (r, a, d + 1)
                if i + 1 > frontier.get(nxt, -1):
                    frontier[nxt] = i + 1
    return False


def _span_touches_change(
    span: tuple[int, int] | None,
    own_changed: Sequence[int],
    other_changed: Sequence[int],
    idx_map: dict[int, int],
) -> bool:
    """True when *span* overlaps a changed block on its own side or strictly straddles one on the other side."""
    if span is None:
        return False
    lo, hi = span
    if any(lo <= idx <= hi for idx in own_changed):
        return True
    mapped = [idx_map[idx] for idx in range(lo, hi + 1) if idx in idx_map]
    if len(mapped) >= 2:
        m_lo, m_hi = min(mapped), max(mapped)
        if any(m_lo < idx < m_hi for idx in other_changed):
            return True
    return False


def _mark_overlaps_change(
    b_span: tuple[int, int] | None,
    a_span: tuple[int, int] | None,
    after_is_range: bool,
    changed_b: Sequence[int],
    changed_a: Sequence[int],
    b_to_a: dict[int, int],
    a_to_b: dict[int, int],
) -> bool:
    """True when a bookmark or comment legitimately overlaps a changed body block."""
    b_hit = _span_touches_change(b_span, changed_b, changed_a, b_to_a)
    a_hit = _span_touches_change(a_span, changed_a, changed_b, a_to_b)
    shares_kept = (
        b_span is not None
        and a_span is not None
        and any(
            idx in b_to_a and a_span[0] <= b_to_a[idx] <= a_span[1]
            for idx in range(b_span[0], b_span[1] + 1)
        )
    )
    return (b_hit and (a_hit or shares_kept or not after_is_range)) or (a_hit and shares_kept)


def _bookmark_diffs(
    before: WriterSnap,
    after: WriterSnap,
    changed_b: Sequence[int],
    changed_a: Sequence[int],
    b_to_a: dict[int, int],
    a_to_b: dict[int, int],
) -> list[str]:
    """Compare bookmarks by name and count, omitting marked text only when the bookmark overlaps a changed block."""
    b_bms: dict[str, tuple[bool, str]] = before["parts"]["bookmarks"]
    a_bms: dict[str, tuple[bool, str]] = after["parts"]["bookmarks"]
    b_spans = before["anchor_blocks"].bookmarks
    a_spans = after["anchor_blocks"].bookmarks

    b_cmp: dict[str, Any] = dict(b_bms)
    a_cmp: dict[str, Any] = dict(a_bms)
    for name in b_bms.keys() & a_bms.keys():
        if b_bms[name] == a_bms[name]:
            continue
        if _mark_overlaps_change(
            b_spans.get(name), a_spans.get(name), a_bms[name][0], changed_b, changed_a, b_to_a, a_to_b
        ):
            b_cmp[name] = None
            a_cmp[name] = None

    return [] if b_cmp == a_cmp else roundtrip_differences({"bookmarks": b_cmp}, {"bookmarks": a_cmp})


def _comment_diffs(
    before: WriterSnap,
    after: WriterSnap,
    changed_b: Sequence[int],
    changed_a: Sequence[int],
    b_to_a: dict[int, int],
    a_to_b: dict[int, int],
) -> list[str]:
    """Compare comments by author, text and count, omitting marked text only when a comment overlaps a changed block."""
    b_comms: Sequence[tuple[Any, ...]] = before["parts"]["comments"]
    a_comms: Sequence[tuple[Any, ...]] = after["parts"]["comments"]
    b_spans = before["anchor_blocks"].comments
    a_spans = after["anchor_blocks"].comments

    b_groups: dict[tuple[Any, ...], list[tuple[tuple[Any, ...], tuple[int, int] | None]]] = {}
    for comm, span in zip(b_comms, b_spans, strict=True):
        b_groups.setdefault(comm[:4], []).append((comm, span))
    a_groups: dict[tuple[Any, ...], list[tuple[tuple[Any, ...], tuple[int, int] | None]]] = {}
    for comm, span in zip(a_comms, a_spans, strict=True):
        a_groups.setdefault(comm[:4], []).append((comm, span))

    b_out: list[tuple[Any, ...]] = []
    a_out: list[tuple[Any, ...]] = []
    for key in sorted(b_groups.keys() | a_groups.keys(), key=repr):
        # Cancel identical comments on untouched blocks first so a changed sibling is not cancelled instead.
        b_items = sorted(b_groups.get(key, ()), key=lambda it: _span_touches_change(it[1], changed_b, changed_a, b_to_a))
        a_items = sorted(a_groups.get(key, ()), key=lambda it: _span_touches_change(it[1], changed_a, changed_b, a_to_b))
        a_counts = Counter(comm for comm, _span in a_items)
        b_rem: list[tuple[tuple[Any, ...], tuple[int, int] | None]] = []
        matched = Counter[tuple[Any, ...]]()
        for comm, span in b_items:
            if a_counts[comm] > 0:
                a_counts[comm] -= 1
                matched[comm] += 1
            else:
                b_rem.append((comm, span))
        a_rem: list[tuple[tuple[Any, ...], tuple[int, int] | None]] = []
        for comm, span in a_items:
            if matched[comm] > 0:
                matched[comm] -= 1
            else:
                a_rem.append((comm, span))

        if len(b_rem) == len(a_rem):
            for (b_comm, b_span), (a_comm, a_span) in zip(b_rem, a_rem, strict=True):
                if _mark_overlaps_change(b_span, a_span, a_comm[5], changed_b, changed_a, b_to_a, a_to_b):
                    continue
                b_out.append(b_comm)
                a_out.append(a_comm)
        else:
            b_out.extend(comm for comm, _span in b_rem)
            a_out.extend(comm for comm, _span in a_rem)

    if b_out == a_out:
        return []
    return roundtrip_differences({"comments": sorted(b_out, key=repr)}, {"comments": sorted(a_out, key=repr)})


def _comparable_styles_pair(
    before: WriterSnap,
    after: WriterSnap,
    *,
    strip_docx_helpers: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Normalise two ``styles`` parts for comparison.

    - Drops any ``NumberingStyles`` entry that is ``None`` (unmaterialized built-in) on either side.
    - For ``PageStyles``, compares only styles unused on both sides while still reporting a page
      style deleted from the document completely.
    - When *strip_docx_helpers* is true, drops ``.docx`` export helper styles (``ListLabel *``,
      ``Bullets``, ``WWNum*``).
    """
    b_styles: dict[str, dict[str, Any]] = before["parts"]["styles"]
    a_styles: dict[str, dict[str, Any]] = after["parts"]["styles"]
    b_used_pages = set(before["parts"]["page"]["styles"])
    a_used_pages = set(after["parts"]["page"]["styles"])

    b_out: dict[str, dict[str, Any]] = {}
    a_out: dict[str, dict[str, Any]] = {}
    for fam in _STYLE_FAMILIES:
        b_fam = b_styles[fam]
        a_fam = a_styles[fam]
        if strip_docx_helpers and fam == "CharacterStyles":
            b_fam = {
                k: v
                for k, v in b_fam.items()
                if not k.startswith(_DOCX_HELPER_CHAR_STYLE_PREFIX) and k not in _DOCX_HELPER_CHAR_STYLES
            }
            a_fam = {
                k: v
                for k, v in a_fam.items()
                if not k.startswith(_DOCX_HELPER_CHAR_STYLE_PREFIX) and k not in _DOCX_HELPER_CHAR_STYLES
            }
        elif strip_docx_helpers and fam == "NumberingStyles":
            b_fam = {k: v for k, v in b_fam.items() if not k.startswith(_DOCX_HELPER_NUM_STYLE_PREFIX)}
            a_fam = {k: v for k, v in a_fam.items() if not k.startswith(_DOCX_HELPER_NUM_STYLE_PREFIX)}
        if fam == "PageStyles":
            b_fam = {k: v for k, v in b_fam.items() if k not in a_used_pages}
            a_fam = {k: v for k, v in a_fam.items() if k not in b_used_pages}
        unmaterialized = {k for k, v in b_fam.items() if v is None} | {k for k, v in a_fam.items() if v is None}
        b_out[fam] = {k: v for k, v in b_fam.items() if k not in unmaterialized}
        a_out[fam] = {k: v for k, v in a_fam.items() if k not in unmaterialized}
    return b_out, a_out


def _same_chart(ref: tuple[Any, ...], entry: tuple[Any, ...]) -> bool:
    """True when *entry* is the chart *ref* after reading it: width off by at most 4, a missing subtitle now empty."""
    anchor, clsid, size, props, chart = ref
    b_anchor, b_clsid, b_size, b_props, b_chart = entry
    return (
        (anchor, clsid, size[1]) == (b_anchor, b_clsid, b_size[1])
        and abs(size[0] - b_size[0]) <= 4
        and abs(props["Width"] - b_props["Width"]) <= 4
        and {**props, "Width": None} == {**b_props, "Width": None}
        and {**chart, "titles": {**chart["titles"], "sub": chart["titles"]["sub"] or ""}}
        == {**b_chart, "titles": {**b_chart["titles"], "sub": b_chart["titles"]["sub"] or ""}}
    )


def _absorb_chart_drift(ref: WriterSnap, snap: WriterSnap) -> WriterSnap:
    """*snap* with each body chart that only drifted from one in *ref* replaced by that one."""
    old_charts = [entry for entry in ref["parts"]["embedded"] if entry[-1] is not None]
    if not old_charts:
        return snap
    entries = [
        next((old for old in old_charts if entry[-1] is not None and _same_chart(old, entry)), entry)
        for entry in snap["parts"]["embedded"]
    ]
    return {**snap, "parts": {**snap["parts"], "embedded": sorted(entries, key=repr)}}


def writer_differences(before: WriterSnap, after: WriterSnap, allowed: Allowed | None = None) -> list[str]:
    """Return differences between *before* and *after* outside *allowed*."""
    rule = NO_CHANGE if allowed is None else allowed
    diffs: list[str] = []
    if rule.lost_before is not None:
        # The body is compared as it was; the other parts without what the edit deletes.
        before = {**before, "parts": rule.lost_before["parts"], "anchor_blocks": rule.lost_before["anchor_blocks"]}
    after = _absorb_chart_drift(before, after)

    b_body = [comparable_block(b) for b in before["body"]]
    a_body = [comparable_block(b) for b in after["body"]]
    if not _body_fits(b_body, a_body, rule):
        diffs.extend(roundtrip_differences({"body": b_body}, {"body": a_body}))

    body_edit_allowed = bool(rule.replaced or rule.added or rule.removed)
    body_change_map: tuple[list[int], list[int], dict[int, int], dict[int, int]] | None = None

    def _body_changes() -> tuple[list[int], list[int], dict[int, int], dict[int, int]]:
        nonlocal body_change_map
        if body_change_map is None:
            pairs = _lcs_pairs(b_body, a_body)
            kept_b = {i for i, _j in pairs}
            kept_a = {j for _i, j in pairs}
            body_change_map = (
                [i for i in range(len(b_body)) if i not in kept_b],
                [j for j in range(len(a_body)) if j not in kept_a],
                dict(pairs),
                {j: i for i, j in pairs},
            )
        return body_change_map

    for part_name, b_val in before["parts"].items():
        if part_name in rule.parts:
            continue
        a_val = after["parts"][part_name]
        if b_val == a_val:
            continue
        if body_edit_allowed and part_name == "bookmarks":
            diffs.extend(_bookmark_diffs(before, after, *_body_changes()))
        elif body_edit_allowed and part_name == "comments":
            diffs.extend(_comment_diffs(before, after, *_body_changes()))
        elif body_edit_allowed and part_name == "index_marks":
            # A mark is recorded with its paragraph's text, so only unchanged blocks can be compared.
            changed_b, changed_a, b_to_a, _a_to_b = _body_changes()
            kept = [(b_to_a[i], text, entry) for i, text, entry in b_val if i not in changed_b]
            found = [mark for mark in a_val if mark[0] not in changed_a]
            if kept != found:
                diffs.extend(roundtrip_differences({part_name: kept}, {part_name: found}))
        elif part_name == "styles":
            b_st, a_st = _comparable_styles_pair(before, after)
            if b_st != a_st:
                diffs.extend(roundtrip_differences({"styles": b_st}, {"styles": a_st}))
        else:
            diffs.extend(roundtrip_differences({part_name: b_val}, {part_name: a_val}))

    return diffs


def _lcs_pairs(left: Sequence[Any], right: Sequence[Any]) -> list[tuple[int, int]]:
    """Exact longest-common-subsequence index pairs ``(i, j)`` where ``left[i] == right[j]``."""
    m, n = len(left), len(right)
    prefix = 0
    while prefix < m and prefix < n and left[prefix] == right[prefix]:
        prefix += 1
    suffix = 0
    while prefix + suffix < m and prefix + suffix < n and left[m - 1 - suffix] == right[n - 1 - suffix]:
        suffix += 1

    mid_m = m - prefix - suffix
    mid_n = n - prefix - suffix
    pairs: list[tuple[int, int]] = [(k, k) for k in range(prefix)]
    if mid_m > 0 and mid_n > 0:
        dp = [[0] * (mid_n + 1) for _idx in range(mid_m + 1)]
        for i in range(mid_m - 1, -1, -1):
            li = left[prefix + i]
            row = dp[i]
            below = dp[i + 1]
            for j in range(mid_n - 1, -1, -1):
                if li == right[prefix + j]:
                    row[j] = 1 + below[j + 1]
                else:
                    row[j] = below[j] if below[j] >= row[j + 1] else row[j + 1]
        i, j = 0, 0
        while i < mid_m and j < mid_n:
            if left[prefix + i] == right[prefix + j]:
                pairs.append((prefix + i, prefix + j))
                i += 1
                j += 1
            elif dp[i + 1][j] >= dp[i][j + 1]:
                i += 1
            else:
                j += 1
    pairs.extend((m - suffix + k, n - suffix + k) for k in range(suffix))
    return pairs


def writer_save_snapshots(ctx: Any, doc: Any) -> dict[str, WriterSnap]:
    """Save *doc* as ``.odt`` and ``.docx``, reopen each hidden, and snapshot it."""
    out: dict[str, WriterSnap] = {}
    with reloaded_as(ctx, doc, ".odt", "writer8") as odt_doc:
        out[".odt"] = writer_snapshot(odt_doc)
    docx_loader = reloaded_as_docx(ctx, doc)
    with docx_loader as docx_doc:
        snap = writer_snapshot(docx_doc)
        snap["file_problems"] = check_saved_file(docx_loader.path)
        out[".docx"] = snap
    return out


def _body_delta(
    before: Sequence[dict[str, Any]], after: Sequence[dict[str, Any]]
) -> tuple[list[Any], list[Any], list[Any]]:
    """Removed texts, added texts, and nearest preceding kept-block anchor text for each added block."""
    b_cmp = [comparable_block(b, for_save=True) for b in before]
    a_cmp = [comparable_block(b, for_save=True) for b in after]
    pairs = _lcs_pairs(b_cmp, a_cmp)
    kept_b = {i for i, _j in pairs}
    kept_a = {j for _i, j in pairs}
    removed = [_block_text(before[i]) for i in range(len(before)) if i not in kept_b]
    added: list[Any] = []
    anchors: list[Any] = []
    last_kept: Any = None
    for j, block in enumerate(after):
        text = _block_text(block)
        if j in kept_a:
            last_kept = text
        else:
            added.append(text)
            anchors.append(last_kept)
    return removed, added, anchors


def _strip_cell_names(block_text: Any) -> Any:
    if isinstance(block_text, tuple) and len(block_text) == 2 and block_text[0] == "table":
        return ("table", tuple(tuple(_strip_cell_names(e) for e in els) for _cname, els in block_text[1]))
    return block_text


def _delta_units(items: Sequence[Any], kind: str) -> list[Any]:
    """Split delta items into comparable units (paragraphs, nameless table cells, notes, or comments)."""
    out: list[Any] = []
    if kind == "body":
        for item in items:
            if isinstance(item, tuple) and len(item) == 2 and item[0] == "table":
                for _cname, cell_els in item[1]:
                    out.append(tuple(_strip_cell_names(e) for e in cell_els))
            else:
                out.append(item)
    elif kind in ("header", "footer"):
        for region_texts in items:
            out.extend(_delta_units(region_texts, "body"))
    elif kind == "notes":
        for note_kind, note_texts in items:
            for unit in _delta_units(note_texts, "body"):
                out.append((note_kind, unit))
    else:
        out.extend(items)
    return out


def _extract_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, tuple):
        for part in value:
            _extract_strings(part, out)


def _unit_words(counts: Counter[Any]) -> Counter[str]:
    words: Counter[str] = Counter()
    for unit, mult in counts.items():
        strings: list[str] = []
        _extract_strings(unit, strings)
        for text in strings:
            for tok in _SAVE_WORD_RE.findall(_SAVE_MARKER_RE.sub(" ", text)):
                words[tok] += mult
    return words


def _save_delta_diffs(
    label: str,
    o_rem: list[Any],
    o_add: list[Any],
    s_rem: list[Any],
    s_add: list[Any],
) -> list[str]:
    """Compare open vs saved deltas: exact when removed texts match, otherwise removed-unit count and net new words."""
    if o_rem == s_rem:
        if o_add == s_add:
            return []
        return roundtrip_differences({f"{label}.added": o_add}, {f"{label}.added": s_add})

    if not o_rem and not o_add:
        return roundtrip_differences(
            {f"{label}.removed": o_rem, f"{label}.added": o_add},
            {f"{label}.removed": s_rem, f"{label}.added": s_add},
        )

    def shape(rem: list[Any], add: list[Any]) -> tuple[int, Counter[str]]:
        r_units = Counter(_delta_units(rem, label))
        a_units = Counter(_delta_units(add, label))
        gone = r_units - a_units
        new = a_units - r_units
        return sum(gone.values()), _unit_words(new) - _unit_words(gone)

    if shape(o_rem, o_add) == shape(s_rem, s_add):
        return []

    diffs = roundtrip_differences({f"{label}.removed": o_rem}, {f"{label}.removed": s_rem})
    if o_add != s_add:
        diffs.extend(roundtrip_differences({f"{label}.added": o_add}, {f"{label}.added": s_add}))
    return diffs


def _region_text_set(part: dict[str, Any]) -> set[tuple[Any, ...]]:
    """Distinct non-empty region block-text tuples, independent of page style names and mirror copies."""
    out: set[tuple[Any, ...]] = set()
    for els in part["regions"].values():
        texts = tuple(_block_text(b) for b in els)
        if any(t != "" for t in texts):
            out.add(texts)
    return out


def _note_key(note: tuple[str, str, Sequence[dict[str, Any]]]) -> tuple[str, tuple[Any, ...]]:
    kind, _lbl, els = note
    return (
        kind,
        tuple(t.lstrip(" \t") if isinstance(t := _block_text(b), str) else t for b in els),
    )


def _save_notes(
    notes: Sequence[tuple[str, str, Sequence[dict[str, Any]]]],
) -> list[tuple[str, str, list[dict[str, Any]]]]:
    """Normalise note paragraphs the same way body save checks drop DEFAULT tab stops."""
    return [(kind, label, [comparable_block(block, for_save=True) for block in els]) for kind, label, els in notes]


def _notes_delta(
    before: Sequence[tuple[str, str, Sequence[dict[str, Any]]]],
    after: Sequence[tuple[str, str, Sequence[dict[str, Any]]]],
) -> tuple[list[tuple[str, tuple[Any, ...]]], list[tuple[str, tuple[Any, ...]]]]:
    b_cmp = [(kind, [comparable_block(b, for_save=True) for b in els]) for kind, _lbl, els in before]
    a_cmp = [(kind, [comparable_block(b, for_save=True) for b in els]) for kind, _lbl, els in after]
    pairs = _lcs_pairs(b_cmp, a_cmp)
    kept_b = {i for i, _j in pairs}
    kept_a = {j for _i, j in pairs}
    removed = [_note_key(before[i]) for i in range(len(before)) if i not in kept_b]
    added = [_note_key(after[j]) for j in range(len(after)) if j not in kept_a]
    return removed, added


def _counter_delta(before: Sequence[Any], after: Sequence[Any]) -> tuple[list[Any], list[Any]]:
    c_before = Counter(before)
    c_after = Counter(after)
    removed = sorted((c_before - c_after).elements(), key=repr)
    added = sorted((c_after - c_before).elements(), key=repr)
    return removed, added


def _strip_line_end_ws(text: str) -> str:
    """Strip spaces and tabs at the end of every line (matches .docx export trimming)."""
    return _LINE_END_WS_RE.sub("", text)


_TOC_BOOKMARK_RE = re.compile(r"^_toc\d+$")


def _save_bookmarks(bookmarks: dict[str, tuple[bool, str]]) -> dict[str, tuple[bool, str]]:
    """Strip line-end whitespace and fold ``_toc<N>`` names.

    ``N`` is a node index (``sw/source/filter/ww8/wrtw8nds.cxx:2467``), so it shifts when blocks
    are added. Two heading links to the same heading share one bookmark.
    """
    out: dict[str, tuple[bool, str]] = {}
    toc: list[tuple[bool, str]] = []
    for name, (is_range, marked) in bookmarks.items():
        value = (is_range, _strip_line_end_ws(marked))
        if _TOC_BOOKMARK_RE.match(name):
            toc.append(value)
        else:
            out[name] = value
    for idx, value in enumerate(sorted(toc, key=repr)):
        out[f"_toc{idx}"] = value
    return out


def _drop_new_styles_missing_from_save(
    open_styles: dict[str, dict[str, Any]],
    before_styles: dict[str, dict[str, Any]],
    saved_styles: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Drop page and frame styles the edit added when the saved file did not write them.

    A `.docx` reload omits unused page and frame styles, so clone and import of those families
    would otherwise fail the save check even though the open document kept the new style.
    """
    out = {family: dict(entries) for family, entries in open_styles.items()}
    for family in ("PageStyles", "FrameStyles"):
        before_names = set(before_styles.get(family, {}))
        saved_names = set(saved_styles.get(family, {}))
        out[family] = {
            name: entry
            for name, entry in out.get(family, {}).items()
            if name in before_names or name in saved_names
        }
    return out


def _save_comments(comments: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    return [
        (auth, content, parent, resolved, _strip_line_end_ws(marked), is_range)
        for auth, content, parent, resolved, marked, is_range in comments
    ]


def _is_empty_region(els: Sequence[dict[str, Any]]) -> bool:
    """True when *els* contains only empty paragraphs with no runs, list labels, or anchored objects."""
    for block in els:
        if "cells" in block:
            return False
        if block["text"] or block["runs"] or block["anchored"] or block["ListLabelString"]:
            return False
    return True


def _region_objects(part: dict[str, Any]) -> list[Any]:
    """All header/footer objects across regions, independent of page style names."""
    return sorted((obj for objs in part["objects"].values() for obj in objs), key=repr)


def _comparable_save_object(entry: tuple[str, Any]) -> tuple[str, Any]:
    """Drop table and list names inside a header or footer text frame; a .docx save renames them."""
    kind, obj = entry
    if kind != "frame":
        return entry
    anchor, props, els = obj
    return kind, (anchor, props, [comparable_block(b, for_save=True) for b in els])


def _absorb_column_drift(ref: Any, value: Any) -> Any:
    """*value* with text column widths that are within 2 of *ref*'s taken from *ref*.

    A .docx save rounds the relative widths of text columns by 1 or 2.
    """
    if isinstance(ref, dict) and isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            old = ref.get(key)
            if (
                key == "columns"
                and isinstance(old, tuple)
                and len(old) == len(item)
                and all(abs(a[0] - b[0]) <= 2 and a[1:] == b[1:] for a, b in zip(old, item, strict=True))
            ):
                out[key] = old
            else:
                out[key] = _absorb_column_drift(old, item)
        return out
    if isinstance(ref, list) and isinstance(value, list) and len(ref) == len(value):
        return [_absorb_column_drift(a, b) for a, b in zip(ref, value, strict=True)]
    return value


_CONVERTED_STYLE_RE = re.compile(r"Converted\d+")


def _page_style_content(snap: WriterSnap, style: str) -> str:
    """What page style *style* holds: its page, header and footer settings and texts, without any style number."""
    parts = snap["parts"]
    held: list[Any] = [parts["page"]["styles"][style]]
    for name in ("header", "footer"):
        part = parts[name]
        held.append((part["on"].get(style), part["props"].get(style)))
        held.append(_comparable_save_regions({
            key.split("/", 1)[1]: els for key, els in part["regions"].items() if key.split("/", 1)[0] == style
        }))
    return _CONVERTED_STYLE_RE.sub("Converted", repr(held))


def _renumbered_page_styles(initial: WriterSnap, final: WriterSnap) -> WriterSnap:
    """*final* with its ``ConvertedN`` page styles renamed to the *initial* style holding the same.

    The .docx import numbers these styles in document order, so a new page break renumbers them.
    """
    old_names = [s for s in initial["parts"]["page"]["styles"] if _CONVERTED_STYLE_RE.fullmatch(s)]
    new_names = [s for s in final["parts"]["page"]["styles"] if _CONVERTED_STYLE_RE.fullmatch(s)]
    old_content = {s: _page_style_content(initial, s) for s in old_names}
    renames: dict[str, str] = {}
    for new in new_names:
        content = _page_style_content(final, new)
        # Keep the number when it already fits, so two styles holding the same do not swap.
        for old in sorted(old_names, key=lambda s: s != new):
            if old_content[old] == content and old not in renames.values():
                renames[new] = old
                break
    if all(new == old for new, old in renames.items()):
        return final
    # A style without a partner must not take a name that a renamed one now has.
    for new in new_names:
        if new not in renames and new in renames.values():
            renames[new] = f"{new} (unmatched)"

    def name_of(style: Any) -> Any:
        return renames.get(style, style)

    def followed(props: dict[str, Any]) -> dict[str, Any]:
        # A page style follows itself unless told otherwise, so the name is inside its properties too.
        return {**props, "FollowStyle": name_of(props["FollowStyle"])} if "FollowStyle" in props else props

    def by_region(entries: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in entries.items():
            style, sep, region = key.partition("/")
            out[f"{name_of(style)}{sep}{region}"] = value
        return out

    parts = dict(final["parts"])
    page = parts["page"]
    parts["page"] = {
        "first": (name_of(page["first"][0]), page["first"][1]),
        "styles": {name_of(s): followed(props) for s, props in page["styles"].items()},
    }
    for name in ("header", "footer"):
        parts[name] = {key: by_region(value) for key, value in parts[name].items()}
    out = dict(final)
    out["parts"] = parts
    out["body"] = [{**b, "PageDescName": name_of(b.get("PageDescName"))} for b in final["body"]]
    out["first_page_style"] = name_of(final["first_page_style"])
    out["region_heights"] = by_region(final["region_heights"])
    return out


def _save_normalised_region_part(part: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """Treat an enabled header/footer holding only empty paragraphs (and no objects) as off.

    Returns ``(normalised_part, collapsed_styles)`` where *collapsed_styles* names page styles
    whose on-and-empty header/footer was folded to off.
    """
    objects = part["objects"]
    regions: dict[str, list[dict[str, Any]]] = {}
    non_empty_styles: set[str] = set()
    for region_key, els in part["regions"].items():
        if not _is_empty_region(els) or objects.get(region_key):
            regions[region_key] = els
            non_empty_styles.add(region_key.split("/", 1)[0])
    for region_key, objs in objects.items():
        if objs:
            non_empty_styles.add(region_key.split("/", 1)[0])
    collapsed: set[str] = set()
    on: dict[str, bool] = {}
    for style_name, is_on in part["on"].items():
        if is_on and style_name not in non_empty_styles:
            on[style_name] = False
            collapsed.add(style_name)
        else:
            on[style_name] = is_on
    props = {
        style_name: ({} if style_name in collapsed or not on.get(style_name) else p)
        for style_name, p in part.get("props", {}).items()
    }
    kept_objects = {k: tuple(_comparable_save_object(o) for o in v) for k, v in objects.items() if v}
    return {"on": on, "props": props, "regions": regions, "objects": kept_objects}, collapsed


def _pair_folded(
    a_norm: tuple[dict[str, Any], set[str]],
    b_norm: tuple[dict[str, Any], set[str]],
) -> tuple[set[str], set[str]]:
    """Styles whose header/footer counts as off on both sides of a compared pair."""
    both_off = {
        sname
        for sname in a_norm[0]["on"].keys() | b_norm[0]["on"].keys()
        if not a_norm[0]["on"].get(sname) and not b_norm[0]["on"].get(sname)
    }
    return a_norm[1] & both_off, b_norm[1] & both_off


def _save_normalised_page(
    snap: WriterSnap,
    collapsed_hdr: set[str],
    collapsed_ftr: set[str],
) -> dict[str, Any]:
    """Restore body TopMargin/BottomMargin for page styles whose on-and-empty header/footer was folded to off.

    When .docx export emits an empty header/footer on another section to prevent Word's
    linkToPrevious inheritance, LibreOffice's importer splits the page margin into
    ``TopMargin + HeaderHeight`` (``sw/source/writerfilter/dmapper/PropertyMap.cxx``,
    ``SectionPropertyMap::PrepareHeaderFooterProperties``). Page margins below 1 mm are out of
    range because LibreOffice clamps header/footer height to ``MIN_HEAD_FOOT_HEIGHT`` (100,
    ``PropertyMap.cxx:910`` and ``:1133-1134``).
    """
    page = snap["parts"]["page"]
    if not collapsed_hdr and not collapsed_ftr:
        return page
    heights: dict[str, tuple[int, int]] = snap["region_heights"]
    styles: dict[str, dict[str, Any]] = {}
    for sname, props in page["styles"].items():
        if sname in collapsed_hdr or sname in collapsed_ftr:
            updated = dict(props)
            h_ht, f_ht = heights.get(sname, (0, 0))
            if sname in collapsed_hdr and h_ht:
                updated["TopMargin"] = int(updated["TopMargin"]) + h_ht
            if sname in collapsed_ftr and f_ht:
                updated["BottomMargin"] = int(updated["BottomMargin"]) + f_ht
            styles[sname] = updated
        else:
            styles[sname] = props
    return {"first": page["first"], "styles": styles}


def _frame_texts(snap: WriterSnap) -> tuple[str, ...]:
    texts: list[str] = []
    for frame in snap["parts"]["frames"]:
        els = frame[2] if isinstance(frame, tuple) and len(frame) == 3 else []
        texts.extend(block["text"] for block in els if "cells" not in block and block["text"])
    return tuple(texts)


def _shape_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("text") or "")
    return ""


def _shape_texts(snap: WriterSnap) -> tuple[str, ...]:
    # Empty shape texts appear when a .docx reload turns a picture or formula into a CustomShape.
    return tuple(text for item in snap["parts"]["shapes"] if (text := _shape_text(item)))


def _text_lines(texts: Sequence[str]) -> tuple[str, ...]:
    return tuple(line for text in texts for line in text.splitlines() if line.strip())


def _shapes_without_frame_texts(shapes: Sequence[Any], frame_texts: Sequence[str]) -> tuple[Any, ...]:
    """Drop the CustomShape entries a .docx reload created from text frames; keep every other shape."""
    remaining = list(frame_texts)
    kept: list[Any] = []
    for item in shapes:
        text = _shape_text(item)
        if text and text in remaining:
            remaining.remove(text)
            continue
        kept.append(item)
    return tuple(kept)


def _body_has_formula(blocks: Sequence[dict[str, Any]]) -> bool:
    for block in blocks:
        if "cells" not in block:
            continue
        for _cname, props, els in block["cells"]:
            if props.get("formula") or _body_has_formula(els):
                return True
    return False


def _blank_formula_snap(snap: WriterSnap) -> WriterSnap:
    """Copy *snap* with formula-cell shown text cleared. The open value can stay stale until reload."""
    out = dict(snap)
    out["body"] = [comparable_block(block, for_save=True) for block in snap["body"]]
    return out


def _within_length_tolerance(a: Any, b: Any, tol: int = _STYLE_LENGTH_TOLERANCE) -> bool:
    return type(a) is int and type(b) is int and abs(a - b) <= tol


def _style_prop_equal_for_save(prop: str, a: Any, b: Any, tol: int = _STYLE_LENGTH_TOLERANCE) -> bool:
    """True when style property *prop* matches within *tol* (1/100 mm) on length slots for saved-copy comparison."""
    if a == b:
        return True
    if prop in _STYLE_LENGTH_PROPS:
        return _within_length_tolerance(a, b, tol)
    if prop in _STYLE_BORDER_PROPS:
        # BorderLine / BorderLine2 tuple: (Color, InnerLineWidth, OuterLineWidth, LineDistance, LineStyle, LineWidth).
        if not (isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) == 6):
            return False
        return (
            a[0] == b[0]
            and a[4] == b[4]
            and all(a[i] == b[i] or _within_length_tolerance(a[i], b[i], tol) for i in (1, 2, 3, 5))
        )
    if prop == "ParaTabStops":
        # Tuple of (Position, Alignment, FillChar); Position is 1/100 mm.
        if not (isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b)):
            return False
        return all(
            isinstance(x, tuple)
            and isinstance(y, tuple)
            and len(x) == len(y) == 3
            and (x[0] == y[0] or _within_length_tolerance(x[0], y[0], tol))
            and x[1:] == y[1:]
            for x, y in zip(a, b)
        )
    if prop == "ParaLineSpacing":
        # (Mode, Height); Height is 1/100 mm unless Mode == 0 (proportional percentage).
        if not (isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) == 2):
            return False
        return a[0] == b[0] and a[0] != 0 and _within_length_tolerance(a[1], b[1], tol)
    if prop == "DropCapFormat":
        # (Lines, Count, Distance); Distance is 1/100 mm.
        if not (isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) == 3):
            return False
        return a[:2] == b[:2] and _within_length_tolerance(a[2], b[2], tol)
    if prop == "columns":
        # TextColumns.columns: tuple of (Width, LeftMargin, RightMargin) where margins are 1/100 mm.
        if not (isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b)):
            return False
        return all(
            isinstance(x, tuple)
            and isinstance(y, tuple)
            and len(x) == len(y) == 3
            and x[0] == y[0]
            and (x[1] == y[1] or _within_length_tolerance(x[1], y[1], tol))
            and (x[2] == y[2] or _within_length_tolerance(x[2], y[2], tol))
            for x, y in zip(a, b)
        )
    return False


def _comparable_save_regions(regions: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Drop table and list names from untouched header/footer regions on save.

    ``.docx`` reload renumbers those names. ``.odt`` is compared the same way, as the body comparison is,
    so a save that loses only a header table's name passes in either format.
    """
    return {k: [comparable_block(b, for_save=True) for b in els] for k, els in regions.items()}


def _comparable_save_frames(frames: Sequence[tuple[Any, Any, Sequence[dict[str, Any]]]]) -> list[tuple[Any, Any, list[dict[str, Any]]]]:
    """Drop table and list names from untouched frame elements on save, for ``.odt`` as well as ``.docx``."""
    return [(anc, props, [comparable_block(b, for_save=True) for b in els]) for anc, props, els in frames]


def _comparable_save_notes(notes: Sequence[tuple[str, str, Sequence[dict[str, Any]]]]) -> list[tuple[str, str, list[dict[str, Any]]]]:
    """Drop table and list names from untouched note elements on save, for ``.odt`` as well as ``.docx``."""
    return [(kind, lbl, [comparable_block(b, for_save=True) for b in els]) for kind, lbl, els in notes]


def _sections_match_except_balance_flip(
    s_init: Sequence[dict[str, Any]],
    s_final: Sequence[dict[str, Any]],
) -> bool:
    """True when *s_final* differs from *s_init* only by ``DontBalanceTextColumns`` flipping False -> True on multi-column sections.

    On ``.docx`` reload, ``SectionPropertyMap::CloseSectionGroup``
    (``sw/source/writerfilter/dmapper/PropertyMap.cxx:1864-1889``) runs for the footnote stream
    without checking ``!rDM_Impl.IsInFootOrEndnote()`` before calling
    ``pPrevSection->DontBalanceTextColumns()``, flipping ``DontBalanceTextColumns`` to ``True``
    on a preceding multi-column continuous section. LibreOffice's own .docx files show the flip
    after other edits too.

    A swap between two otherwise identical sections cannot be seen: ``parts["sections"]`` is sorted, so
    such sections are compared by how many of them have the flag set.
    """
    if len(s_init) != len(s_final):
        return False
    by_base_init: dict[str, list[bool]] = {}
    by_base_final: dict[str, list[bool]] = {}
    multi_col_by_base: dict[str, bool] = {}
    for secs, target in ((s_init, by_base_init), (s_final, by_base_final)):
        for sec in secs:
            base = repr({k: v for k, v in sec.items() if k != "DontBalanceTextColumns"})
            target.setdefault(base, []).append(bool(sec.get("DontBalanceTextColumns")))
            cols = sec.get("TextColumns")
            multi_col_by_base[base] = isinstance(cols, dict) and int(cols.get("count") or 0) > 1
    if set(by_base_init) != set(by_base_final):
        return False
    for base, init_vals in by_base_init.items():
        final_vals = by_base_final[base]
        if len(init_vals) != len(final_vals):
            return False
        if init_vals == final_vals:
            continue
        if not multi_col_by_base[base] or sum(final_vals) < sum(init_vals):
            return False
    return True


def _save_style_diffs(a: Any, b: Any, path: str, out: list[str]) -> None:
    """Compare untouched style mappings/level-tuples on saved copies, tolerating 1/100 mm length rounding."""
    if a == b:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in list(a) + [k for k in b if k not in a]:
            subpath = f"{path}.{key}" if path else str(key)
            if key not in a or key not in b:
                out.append(f"{subpath}: {a.get(key, '<absent>')!r} -> {b.get(key, '<absent>')!r}")
                continue
            va, vb = a[key], b[key]
            if _style_prop_equal_for_save(key, va, vb):
                continue
            if isinstance(va, dict) and isinstance(vb, dict):
                _save_style_diffs(va, vb, subpath, out)
            elif isinstance(va, tuple) and isinstance(vb, tuple) and all(isinstance(el, dict) for el in (*va, *vb)):
                if len(va) != len(vb):
                    out.append(f"{subpath}: length {len(va)} -> {len(vb)} ({va!r} -> {vb!r})")
                else:
                    for idx, (xa, xb) in enumerate(zip(va, vb)):
                        _save_style_diffs(xa, xb, f"{subpath}[{idx}]", out)
            else:
                out.append(f"{subpath}: {va!r} -> {vb!r}")
        return
    out.append(f"{path}: {a!r} -> {b!r}")


def _page_styles_for_save_compare(
    styles: dict[str, dict[str, Any]],
    *,
    docx: bool,
) -> dict[str, dict[str, Any]]:
    """Map ``.docx`` letter page-number styles onto the forms a reload writes back.

    Export writes both ``CHARS_UPPER_LETTER`` (0) and ``CHARS_UPPER_LETTER_N`` (9) as
    ``upperLetter``, and both lower-letter forms as ``lowerLetter``
    (``DocxAttributeOutput::lcl_ConvertNumberingType``,
    ``sw/source/filter/ww8/docxattributeoutput.cxx:7384-7388``). Import reads those
    back as the ``_N`` forms (``ConvertNumberingType``,
    ``sw/source/writerfilter/dmapper/ConversionHelper.cxx:518-522``).
    """
    if not docx:
        return styles
    out: dict[str, dict[str, Any]] = {}
    for name, props in styles.items():
        numbering = props.get("NumberingType")
        if numbering == 0 or numbering == 1:
            out[name] = {**props, "NumberingType": numbering + 9}
        else:
            out[name] = props
    return out


def _page_style_prop_changes(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    docx: bool,
) -> list[tuple[str, str, Any]]:
    """Page-style properties whose value changed between two snapshots that share style names."""
    old = _page_styles_for_save_compare(before["styles"], docx=docx)
    new = _page_styles_for_save_compare(after["styles"], docx=docx)
    found: list[tuple[str, str, Any]] = []
    for name, props in new.items():
        if name not in old:
            continue
        for prop, value in props.items():
            probe: list[str] = []
            _save_style_diffs({prop: old[name].get(prop)}, {prop: value}, "", probe)
            if probe:
                found.append((name, prop, value))
    return found


def _saved_page_value_matches(
    prop: str,
    open_value: Any,
    saved_value: Any,
    *,
    docx: bool,
) -> bool:
    """True when *saved_value* is the open new value, within save length and column-width tolerances."""
    if docx:
        saved_value = _absorb_column_drift({prop: open_value}, {prop: saved_value})[prop]
    probe: list[str] = []
    _save_style_diffs({prop: open_value}, {prop: saved_value}, "", probe)
    return not probe


def _append_save_page_diffs(
    open_init: dict[str, Any],
    open_final: dict[str, Any],
    s_init: dict[str, Any],
    s_final: dict[str, Any],
    diffs: list[str],
    *,
    docx: bool,
) -> None:
    """Require the saved file to hold each page-property change the open document made.

    A file that changed to a different value would pass a check that only asked
    whether the file changed. Style names are not paired across the open document
    and the saved copy: a ``.docx`` reload names the first section's style
    ``Standard`` and later sections ``ConvertedN``
    (``SectionPropertyMap::GetPageStyle``,
    ``sw/source/writerfilter/dmapper/PropertyMap.cxx:484`` and ``:498``).
    """
    open_changes = _page_style_prop_changes(open_init, open_final, docx=docx)
    if not open_changes:
        # Added or removed styles, or a change only to ``first``: names cannot be
        # compared, so keep asking whether the saved file changed at all.
        if s_final == s_init:
            diffs.append("page: open document changed but saved file matched unedited baseline")
        return
    saved_changes = _page_style_prop_changes(s_init, s_final, docx=docx)
    for name, prop, value in open_changes:
        saved_values = [saved for _n, saved_prop, saved in saved_changes if saved_prop == prop]
        if not any(_saved_page_value_matches(prop, value, saved, docx=docx) for saved in saved_values):
            diffs.append(f"page.styles.{name}.{prop}: {value!r} -> {saved_values or 'unchanged'!r}")


def writer_save_differences(
    history: list[WriterSnap],
    initial_saved: WriterSnap,
    final_saved: WriterSnap,
    fmt: str = "",
) -> list[str]:
    """Compare the saved-file delta (initial -> final) against the open-document delta (history[0] -> history[-1])."""
    open_0 = history[0]
    open_final = history[-1]
    # Direct test calls may omit fmt; a .docx reload of a framed document has no frames.
    docx = fmt == ".docx" or (
        not fmt
        and not initial_saved["parts"]["frames"]
        and not final_saved["parts"]["frames"]
        and bool(open_0["parts"]["frames"] or open_final["parts"]["frames"])
    )
    frames_as_shapes = docx and not initial_saved["parts"]["frames"] and not final_saved["parts"]["frames"]
    open_final = _absorb_chart_drift(open_0, open_final)
    final_saved = _absorb_chart_drift(initial_saved, final_saved)
    # .odt keeps the formula and refreshes the shown value; .docx drops the formula and keeps the open value.
    if _body_has_formula(initial_saved["body"]) or _body_has_formula(final_saved["body"]):
        open_0 = _blank_formula_snap(open_0)
        open_final = _blank_formula_snap(open_final)
        initial_saved = _blank_formula_snap(initial_saved)
        final_saved = _blank_formula_snap(final_saved)
    diffs: list[str] = []
    # Only the .docx copy carries the file check's result.
    is_docx = "file_problems" in initial_saved
    if is_docx:
        final_saved = _renumbered_page_styles(initial_saved, final_saved)

    open_removed, open_added, open_anchors = _body_delta(open_0["body"], open_final["body"])
    saved_removed, saved_added, saved_anchors = _body_delta(initial_saved["body"], final_saved["body"])
    diffs.extend(_save_delta_diffs("body", open_removed, open_added, saved_removed, saved_added))
    if len(open_anchors) == len(saved_anchors):
        init_saved_texts = {_block_text(b) for b in initial_saved["body"]}
        for open_anc, saved_anc in zip(open_anchors, saved_anchors):
            if open_anc is not None and open_anc not in init_saved_texts:
                continue
            if open_anc != saved_anc:
                diffs.append(f"body position {open_anc!r} -> {saved_anc!r}")

    norm_hdr = [_save_normalised_region_part(snap["parts"]["header"]) for snap in (open_0, open_final, initial_saved, final_saved)]
    norm_ftr = [_save_normalised_region_part(snap["parts"]["footer"]) for snap in (open_0, open_final, initial_saved, final_saved)]

    for part_name, open_part in open_final["parts"].items():
        open_init_part = open_0["parts"][part_name]
        s_init = initial_saved["parts"][part_name]
        s_final = final_saved["parts"][part_name]
        if part_name == "header":
            open_init_part, open_part, s_init, s_final = (entry[0] for entry in norm_hdr)
        elif part_name == "footer":
            open_init_part, open_part, s_init, s_final = (entry[0] for entry in norm_ftr)
        elif part_name == "page":
            o0_hdr, o1_hdr = _pair_folded(norm_hdr[0], norm_hdr[1])
            s0_hdr, s1_hdr = _pair_folded(norm_hdr[2], norm_hdr[3])
            o0_ftr, o1_ftr = _pair_folded(norm_ftr[0], norm_ftr[1])
            s0_ftr, s1_ftr = _pair_folded(norm_ftr[2], norm_ftr[3])
            open_init_part = _save_normalised_page(open_0, o0_hdr, o0_ftr)
            open_part = _save_normalised_page(open_final, o1_hdr, o1_ftr)
            s_init = _save_normalised_page(initial_saved, s0_hdr, s0_ftr)
            s_final = _save_normalised_page(final_saved, s1_hdr, s1_ftr)
        elif part_name == "bookmarks":
            open_init_part = _save_bookmarks(open_init_part)
            open_part = _save_bookmarks(open_part)
            s_init = _save_bookmarks(s_init)
            s_final = _save_bookmarks(s_final)
        elif part_name == "comments":
            open_init_part = _save_comments(open_init_part)
            open_part = _save_comments(open_part)
            s_init = _save_comments(s_init)
            s_final = _save_comments(s_final)
        elif part_name == "notes":
            open_init_part = _save_notes(open_init_part)
            open_part = _save_notes(open_part)
            s_init = _save_notes(s_init)
            s_final = _save_notes(s_final)
        elif part_name == "frames" and frames_as_shapes:
            # .docx reload turns a text frame into a CustomShape, so the frame text lives in shapes,
            # beside the texts of the drawing shapes.
            open_init_part = tuple(sorted((*_frame_texts(open_0), *_shape_texts(open_0))))
            open_part = tuple(sorted((*_frame_texts(open_final), *_shape_texts(open_final))))
            s_init = tuple(sorted(_shape_texts(initial_saved)))
            s_final = tuple(sorted(_shape_texts(final_saved)))
        elif part_name == "shapes" and frames_as_shapes:
            # Take out the frame's converted shape and compare every remaining shape.
            open_init_part = open_0["parts"]["shapes"]
            open_part = open_final["parts"]["shapes"]
            s_init = _shapes_without_frame_texts(initial_saved["parts"]["shapes"], _frame_texts(open_0))
            s_final = _shapes_without_frame_texts(final_saved["parts"]["shapes"], _frame_texts(open_final))
        elif part_name == "styles":
            open_init_part, open_part = _comparable_styles_pair(open_0, open_final, strip_docx_helpers=True)
            s_init, s_final = _comparable_styles_pair(initial_saved, final_saved, strip_docx_helpers=True)
            if docx:
                # A .docx reload omits unused page and frame styles; .odt keeps them.
                open_init_part = _drop_new_styles_missing_from_save(open_init_part, open_0["parts"]["styles"], s_init)
                open_part = _drop_new_styles_missing_from_save(open_part, open_0["parts"]["styles"], s_final)

        if open_part == open_init_part:
            if is_docx:
                s_final = _absorb_column_drift(s_init, s_final)
            if s_init != s_final:
                if part_name == "styles":
                    _save_style_diffs(s_init, s_final, "styles", diffs)
                elif part_name == "page":
                    if s_init["first"] != s_final["first"]:
                        diffs.extend(
                            roundtrip_differences({"page.first": s_init["first"]}, {"page.first": s_final["first"]})
                        )
                    _save_style_diffs(s_init["styles"], s_final["styles"], "page.styles", diffs)
                elif part_name in ("header", "footer"):
                    for sub in ("on", "regions", "objects"):
                        left_sub = _comparable_save_regions(s_init[sub]) if sub == "regions" else s_init[sub]
                        right_sub = _comparable_save_regions(s_final[sub]) if sub == "regions" else s_final[sub]
                        if left_sub != right_sub:
                            diffs.extend(
                                roundtrip_differences(
                                    {f"{part_name}.{sub}": left_sub},
                                    {f"{part_name}.{sub}": right_sub},
                                )
                            )
                    _save_style_diffs(s_init["props"], s_final["props"], f"{part_name}.props", diffs)
                elif part_name == "frames" and not frames_as_shapes:
                    left_f = _comparable_save_frames(s_init)
                    right_f = _comparable_save_frames(s_final)
                    if left_f != right_f:
                        diffs.extend(roundtrip_differences({"frames": left_f}, {"frames": right_f}))
                elif part_name == "notes":
                    left_n = _comparable_save_notes(s_init)
                    right_n = _comparable_save_notes(s_final)
                    if left_n != right_n:
                        diffs.extend(roundtrip_differences({"notes": left_n}, {"notes": right_n}))
                elif part_name == "sections" and is_docx and _sections_match_except_balance_flip(s_init, s_final):
                    continue
                else:
                    diffs.extend(roundtrip_differences({part_name: s_init}, {part_name: s_final}))
        elif part_name in ("header", "footer"):
            o0_set, o1_set = _region_text_set(open_init_part), _region_text_set(open_part)
            s0_set, s1_set = _region_text_set(s_init), _region_text_set(s_final)
            o_rem, o_add = sorted(o0_set - o1_set, key=repr), sorted(o1_set - o0_set, key=repr)
            s_rem, s_add = sorted(s0_set - s1_set, key=repr), sorted(s1_set - s0_set, key=repr)
            o0_objs, o1_objs = _region_objects(open_init_part), _region_objects(open_part)
            s0_objs, s1_objs = _region_objects(s_init), _region_objects(s_final)
            if o_rem or o_add or s_rem or s_add:
                diffs.extend(_save_delta_diffs(part_name, o_rem, o_add, s_rem, s_add))
            if o0_objs == o1_objs:
                if s0_objs != s1_objs:
                    diffs.extend(
                        roundtrip_differences({f"{part_name}.objects": s0_objs}, {f"{part_name}.objects": s1_objs})
                    )
            # A smaller saved count means export had already dropped a header/footer object (e.g. a chart in .docx).
            elif s0_objs == s1_objs and len(s0_objs) >= len(o0_objs):
                diffs.append(f"{part_name}.objects: open document changed but saved file matched unedited baseline")
            if not (o_rem or o_add or s_rem or s_add) and o0_objs == o1_objs and s_final == s_init:
                diffs.append(f"{part_name}: open document changed but saved file matched unedited baseline")
        elif part_name == "bookmarks":
            o_rem, o_add = _counter_delta(list(open_init_part.items()), list(open_part.items()))
            s_rem, s_add = _counter_delta(list(s_init.items()), list(s_final.items()))
            diffs.extend(_save_delta_diffs("bookmarks", o_rem, o_add, s_rem, s_add))
        elif part_name == "comments":
            o_rem, o_add = _counter_delta(open_init_part, open_part)
            s_rem, s_add = _counter_delta(s_init, s_final)
            diffs.extend(_save_delta_diffs("comments", o_rem, o_add, s_rem, s_add))
        elif part_name == "notes":
            o_rem, o_add = _notes_delta(open_init_part, open_part)
            s_rem, s_add = _notes_delta(s_init, s_final)
            diffs.extend(_save_delta_diffs("notes", o_rem, o_add, s_rem, s_add))
        elif part_name == "frames" and frames_as_shapes:
            o_rem, o_add = _counter_delta(_text_lines(open_init_part), _text_lines(open_part))
            s_rem, s_add = _counter_delta(_text_lines(s_init), _text_lines(s_final))
            diffs.extend(_save_delta_diffs("frames", o_rem, o_add, s_rem, s_add))
        elif part_name == "page":
            _append_save_page_diffs(open_init_part, open_part, s_init, s_final, diffs, docx=docx)
        else:
            if s_final == s_init:
                diffs.append(f"{part_name}: open document changed but saved file matched unedited baseline")

    for prob in new_file_problems(initial_saved.get("file_problems", ()), final_saved.get("file_problems", ())):
        diffs.append(f"saved_file: {prob}")

    return diffs


def writer_can_undo(doc: Any) -> bool:
    """False for a Word file with a chart: reading the chart changes it, and LibreOffice's Undo then fails."""
    if not doc.getURL().lower().endswith((".docx", ".doc")):
        return True
    objects = doc.getEmbeddedObjects()
    return all(
        str(objects.getByName(name).getPropertyValue("CLSID")).upper() != CHART_CLSID
        for name in objects.getElementNames()
    )


def writer_undo_cleared(result: dict[str, Any]) -> bool:
    """True when *result* warns that a Writer page-style mutation cleared the undo stack."""
    return result.get("warning") == _(PAGE_STYLE_UNDO_CLEARED_WARNING)


WRITER_APP: App[WriterSnap, Allowed] = App(
    doc_type="writer",
    snapshot=writer_snapshot,
    differences=writer_differences,
    save_snapshots=writer_save_snapshots,
    save_differences=writer_save_differences,
    undo_cleared=writer_undo_cleared,
    can_undo=writer_can_undo,
    prepare_view=writer_prepare_view,
)


# --- Basic Writer document fixture ------------------------------------------


def _append_paragraph(text: Any, content: str) -> None:
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), content, False)


def _add_document_parts(doc: Any) -> None:
    """Append an endnote, a comment with a reply, a section, and a contents list to the body."""
    text = doc.getText()
    _append_paragraph(text, "Appendix clause covers warranty terms.")
    endnote = doc.createInstance("com.sun.star.text.Endnote")
    text.insertTextContent(_find_phrase(doc, "warranty").getEnd(), endnote, False)
    endnote.getText().setString("Warranty lasts two years.")

    _append_paragraph(text, "Reviewer thread sits on this sentence.")
    add_comment(doc, _find_phrase(doc, "thread sits"), "Bob", "Please confirm wording")
    parent = next(field for field in iter_annotations(doc) if field.getPropertyValue("Author") == "Bob")
    # The reply links to its parent by Name. Keep the Name the comment has: its mark in the text
    # is a bookmark of that name, and a renamed comment loses the mark in .docx.
    reply = doc.createInstance("com.sun.star.text.textfield.Annotation")
    reply.setPropertyValue("Name", "CarolReply")
    reply.setPropertyValue("ParentName", parent.getPropertyValue("Name"))
    reply.setPropertyValue("Author", "Carol")
    reply.setPropertyValue("Content", "Wording confirmed")
    anchor = parent.getAnchor()
    text.insertTextContent(text.createTextCursorByRange(anchor.getStart()), reply, False)

    _append_paragraph(text, "Section clause one applies to suppliers.")
    _append_paragraph(text, "Section clause two applies to buyers.")
    # The paragraph after the section has to exist before the section wraps the two clauses.
    _append_paragraph(text, "Contents follow.")
    first, last = body_paragraphs(text)[-3:-1]
    insert_section(doc, "CharterSection", first, last)

    _append_paragraph(text, "")
    toc = insert_toc(doc, text.getEnd(), title="Contents")
    _append_paragraph(text, "End of charter.")
    toc.update()
    # LibreOffice numbers a row's generated ``__RefHeading`` link afresh on every rebuild of a
    # reused document, which would differ from the opening snapshot the native tests share.
    toc.setPropertyValue("IsProtected", False)
    for row in body_paragraphs(text):
        if row.getPropertyValue("ParaStyleName").startswith("Contents "):
            cursor = text.createTextCursorByRange(row.getStart())
            cursor.gotoRange(row.getEnd(), True)
            cursor.setPropertyToDefault("HyperLinkURL")
    toc.setPropertyValue("IsProtected", True)


def basic_document(doc: Any) -> None:
    """Populate *doc* from BASIC_RECIPE, add the extra tables and objects remaining actions need, then apply Accent 1 theme colors."""
    build_recipe(doc, BASIC_RECIPE)
    text = doc.getText()
    # Extra tables and objects the remaining actions need. Keep them after the job-1 body
    # so first-job targets stay put; a trailing non-empty paragraph keeps end-inserts adding a block.
    host = insert_named_table(doc, "NestHost", 1, 1, {"A1": "HostWord"})
    insert_named_table(doc, "NestedBudget", 1, 1, {"A1": "NestWord"}, at=host.getCellByName("A1").getEnd())

    calc = insert_named_table(
        doc,
        "CalcTable",
        3,
        3,
        {"A1": "Qty", "B1": "Rate", "C1": "Total", "A2": "Hours", "A3": "Days"},
    )
    calc.getCellByName("B2").setValue(4242)
    calc.getCellByName("C2").setValue(10)
    calc.getCellByName("B3").setValue(3)
    calc.getCellByName("C3").setValue(4)
    # Formula refers to other cells so a row or column edit can show whether references follow.
    calc.getCellByName("A2").setFormula("=<B2>+<C2>")

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setSize(Size(4500, 1200))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    text.insertTextContent(text.getEnd(), frame, False)
    frame.setName("CaptionFrame")
    frame.getText().setString("Frame caption sits here.")

    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "Inline logo sits here.", False)
    inline = doc.createInstance("com.sun.star.text.TextGraphicObject")
    inline.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    inline.setPropertyValue("AnchorType", AS_CHARACTER)
    inline.setSize(Size(800, 800))
    found_inline = _find_phrase(doc, "Inline logo sits here.")
    text.insertTextContent(found_inline.getEnd(), inline, False)
    inline.setName("InlineLogo")

    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "See milestones heading link.", False)
    _find_phrase(doc, "milestones heading").setPropertyValue(
        "HyperLinkURL", "#Milestones and Schedules|outline"
    )

    _add_document_parts(doc)

    # Accent 1 theme color on Heading 1 style and on one body word ("studio").
    heading1 = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    heading1.setPropertyValue("CharColor", ACCENT1_RGB)
    heading1.setPropertyValue("CharColorTheme", THEME_ACCENT1)

    paras = body_paragraphs(text)
    themed_cur = select_phrase(text, paras[1], "studio")
    themed_cur.setPropertyValue("CharColor", ACCENT1_RGB)
    themed_cur.setPropertyValue("CharColorTheme", THEME_ACCENT1)

    doc.getUndoManager().clear()


def small_plain_document(doc: Any) -> None:
    """Unprotected body that starts with a paragraph, for ``full_document`` replace."""
    wipe_writer_doc(doc)
    seed_styled_body(
        doc,
        [
            ("Text body", "Plain start paragraph."),
            ("Text body", "Second plain paragraph."),
        ],
    )
    doc.getUndoManager().clear()


def small_table_document(doc: Any) -> None:
    """Unprotected body that starts with a table, for ``full_document`` replace."""
    wipe_writer_doc(doc)
    insert_named_table(doc, "LeadTable", 1, 2, {"A1": "LeadLeft", "B1": "LeadRight"})
    text = doc.getText()
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "After the leading table.", False)
    doc.getUndoManager().clear()


def small_section_document(doc: Any) -> None:
    """Unprotected body that starts with a section, for ``full_document`` replace."""
    wipe_writer_doc(doc)
    seed_styled_body(
        doc,
        [
            ("Text body", "Section start paragraph."),
            ("Text body", "After the section."),
        ],
    )
    paras = body_paragraphs(doc.getText())
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName("LeadSec")
    cursor = doc.getText().createTextCursorByRange(paras[0].getStart())
    cursor.gotoRange(paras[0].getEnd(), True)
    doc.getText().insertTextContent(cursor, section, True)
    doc.getUndoManager().clear()


def empty_end_document(doc: Any) -> None:
    """Body whose last paragraph is empty, so ``target='end'`` writes into that paragraph."""
    small_plain_document(doc)
    text = doc.getText()
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    doc.getUndoManager().clear()


def empty_beginning_document(doc: Any) -> None:
    """Body whose first paragraph is empty, so ``target='beginning'`` writes into that paragraph."""
    wipe_writer_doc(doc)
    text = doc.getText()
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "After the empty start.", False)
    doc.getUndoManager().clear()


def plain_table_document(doc: Any) -> None:
    """``basic_document`` plus an HTML-imported table that a selection across it can replace."""
    basic_document(doc)
    text = doc.getText()
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "Plain table lead.", False)
    insert_named_table(doc, "PlainHtmlTable", 1, 2, {"A1": "PlainLeft", "B1": "PlainRight"})
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "Plain table tail.", False)
    doc.getUndoManager().clear()


_UNSHARED_REGIONS = (
    ("HeaderTextFirst", "Header opening banner"),
    ("HeaderTextLeft", "Header verso banner"),
    ("FooterTextFirst", "Footer opening notice"),
    ("FooterTextLeft", "Footer verso notice"),
)
WATERMARK_TEXT = "DRAFTCOPY"
STALE_HEADING = "Later Heading"
MCP_BOOKMARK_NAME = "_mcp_stale01"


def _standard_page_style(doc: Any) -> Any:
    return doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")


def unshared_regions_document(doc: Any) -> None:
    """``basic_document`` with separate first-page and left-page headers and footers, each with its own text."""
    basic_document(doc)
    style = _standard_page_style(doc)
    for prop in ("FirstIsShared", "HeaderIsShared", "FooterIsShared"):
        style.setPropertyValue(prop, False)
    for prop, content in _UNSHARED_REGIONS:
        style.getPropertyValue(prop).setString(content)
    doc.getUndoManager().clear()


def footer_off_document(doc: Any) -> None:
    """``basic_document`` with the footer switched off."""
    basic_document(doc)
    _standard_page_style(doc).setPropertyValue("FooterIsOn", False)
    doc.getUndoManager().clear()


def footer_empty_document(doc: Any) -> None:
    """``basic_document`` with an empty footer that is still switched on."""
    basic_document(doc)
    _standard_page_style(doc).getPropertyValue("FooterText").setString("")
    doc.getUndoManager().clear()


def watermark_document(doc: Any) -> None:
    """``basic_document`` with a text watermark in the header."""
    basic_document(doc)
    header = _standard_page_style(doc).getPropertyValue("HeaderText")
    shape = insert_watermark_shape(doc, header.getStart(), WATERMARK_TEXT)
    # Only a character-anchored shape is a "Frame" text portion, which is where LibreOffice looks for
    # the watermark to replace (sw/source/core/edit/edfcol.cxx lcl_getWatermark).
    shape.setPropertyValue("AnchorType", AT_CHARACTER)
    doc.getUndoManager().clear()


def stale_toc_document(doc: Any) -> None:
    """``basic_document`` with a heading added after the contents list was built."""
    basic_document(doc)
    _append_paragraph(doc.getText(), STALE_HEADING)
    body_paragraphs(doc.getText())[-1].setPropertyValue("ParaStyleName", "Heading 1")
    doc.getUndoManager().clear()


def outline_link_toc_document(doc: Any) -> None:
    """``basic_document`` with the first contents row linking to its heading by outline name."""
    basic_document(doc)
    toc = doc.getDocumentIndexes().getByIndex(0)
    toc.setPropertyValue("IsProtected", False)
    title = "Quarterly Project Charter"
    row = next(p for p in body_paragraphs(doc.getText()) if p.getString().startswith(f"{title}\t"))
    cursor = doc.getText().createTextCursorByRange(row.getStart())
    cursor.gotoRange(row.getEnd(), True)
    cursor.setPropertyValue("HyperLinkURL", f"#{title}|outline")
    toc.setPropertyValue("IsProtected", True)
    doc.getUndoManager().clear()


def password_section_document(doc: Any) -> None:
    """``basic_document`` with ``CharterSection`` protected by a password."""
    basic_document(doc)
    section = doc.getTextSections().getByName("CharterSection")
    # SvPasswordHelper::GetHashPassword (svl/source/misc/PasswordHelper.cxx) is SHA-1 of the UTF-16LE text.
    key = hashlib.sha1(SECTION_PASSWORD.encode("utf-16-le"), usedforsecurity=False).digest()
    section.setPropertyValues(("IsProtected", "ProtectionKey"), (True, uno.ByteSequence(key)))
    doc.getUndoManager().clear()


def workflow_comment_document(doc: Any) -> None:
    """``basic_document`` with an ``MCP-WORKFLOW`` dashboard comment at the start."""
    basic_document(doc)
    add_comment(doc, doc.getText().getStart(), "MCP-WORKFLOW", "status: drafting")
    doc.getUndoManager().clear()


def mcp_bookmark_document(doc: Any) -> None:
    """``basic_document`` with a stale ``_mcp_`` bookmark."""
    basic_document(doc)
    found = _find_phrase(doc, "Closing summary")
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.Name = MCP_BOOKMARK_NAME
    found.getText().insertTextContent(found, bookmark, True)
    doc.getUndoManager().clear()


_FIXTURE_BUILDERS: dict[str, Any] = {
    "unshared_regions": unshared_regions_document,
    "footer_off": footer_off_document,
    "footer_empty": footer_empty_document,
    "watermark": watermark_document,
    "stale_toc": stale_toc_document,
    "outline_link_toc": outline_link_toc_document,
    "password_section": password_section_document,
    "workflow_comment": workflow_comment_document,
    "mcp_bookmark": mcp_bookmark_document,
}

_FIXTURE_BY_ACTION: dict[str, Any] = {
    **{name: _FIXTURE_BUILDERS[key] for name, key in FIXTURE_KEYS.items()},
    "replace the full document starting with a paragraph": small_plain_document,
    "replace the full document starting with a table": small_table_document,
    "replace the full document starting with a section": small_section_document,
    "insert text at the end into an empty paragraph": empty_end_document,
    "insert text at the beginning into an empty paragraph": empty_beginning_document,
    "replace a selection across a plain table": plain_table_document,
}


def prepare_writer_document(doc: Any, action_name: str | None = None) -> None:
    """Build the fixture *action_name* needs, defaulting to ``basic_document``."""
    builder = _FIXTURE_BY_ACTION.get(action_name or "", basic_document)
    builder(doc)


def writer_fixture_key(action_name: str | None) -> str:
    """Cache key for the fixture *action_name* uses. Empty string is ``basic_document``."""
    if action_name and action_name in _FIXTURE_BY_ACTION:
        return action_name
    return ""


@contextmanager
def open_basic_writer(ctx: Any) -> Iterator[tuple[Any, Callable[[], None]]]:
    """Open a fresh Writer document, build ``basic_document``, and yield ``(doc, reset)``."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        def _reset() -> None:
            basic_document(doc)

        _reset()
        yield doc, _reset


WRITER_TARGET: AppTarget[WriterSnap, Allowed] = AppTarget(
    name="writer",
    app=WRITER_APP,
    actions=ACTIONS,
    known_failures=KNOWN_FAILURES,
    open_doc=open_basic_writer,
)


# --- Starter Writer actions -------------------------------------------------


def _make_refused_call(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    all_texts = "\n".join(all_searchable_texts(view))
    missing = f"missing_needle_{rng.randrange(10000, 99999)}"
    while missing in all_texts:
        missing = f"missing_needle_{rng.randrange(10000, 99999)}"
    return Call(
        args={"target": "search", "old_content": missing, "content": "unused"},
        allowed=NO_CHANGE,
        landed=lambda _before, _after: False,
        expect_refused=True,
    )


REPLACE_WORD = ACTIONS_BY_NAME["replace a word"]
ADD_PARAGRAPH = ACTIONS_BY_NAME["add a paragraph after"]
SET_TABLE_CELL = ACTIONS_BY_NAME["set a cell"]
SET_HEADER_TEXT = ACTIONS_BY_NAME["set the header text"]
ADD_COMMENT = ACTIONS_BY_NAME["add a comment"]
REFUSED_CALL = Action("refused_missing_search", "apply_content", "text", _make_refused_call)

WRITER_ACTIONS: tuple[Action[WriterSnap, Allowed], ...] = (
    REPLACE_WORD,
    ADD_PARAGRAPH,
    SET_TABLE_CELL,
    SET_HEADER_TEXT,
    ADD_COMMENT,
    REFUSED_CALL,
)


def writer_blind_spot_examples(doc: Any) -> list[tuple[str, Any]]:
    """Populate *doc* and return 15 named ``(kind, uno_object)`` examples for blind-spot probing."""
    seed_styled_body(
        doc,
        [
            ("Heading 1", "Probe Heading"),
            ("Text body", "Alpha words inside a styled paragraph."),
            ("Standard", "Numbered list item"),
            ("Standard", "Section paragraph body."),
            ("Standard", "Anchor host paragraph."),
        ],
    )
    paras = body_paragraphs(doc.getText())
    paras[2].setPropertyValue("NumberingStyleName", "Numbering 123")

    portion = paras[1].createEnumeration().nextElement()

    table = insert_named_table(
        doc,
        "ProbeTable",
        2,
        2,
        {"A1": "One", "B1": "Two", "A2": "Three", "B2": "Four"},
        at=paras[4].getStart(),
    )
    row = table.getRows().getByIndex(0)
    cell = table.getCellByName("A1")

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("FooterIsOn", True)

    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    used_style = para_styles.getByName("Text body")
    unused_style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("UnusedProbeStyle", unused_style)
    unused_style = para_styles.getByName("UnusedProbeStyle")

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    doc.getText().insertTextContent(paras[4].getEnd(), frame, False)
    frame.getText().setString("Frame body")

    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 1200))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[4].getEnd(), shape, False)
    shape.setPosition(Point(1000, 500))
    shape.setString("Shape text")

    picture = doc.createInstance("com.sun.star.text.TextGraphicObject")
    picture.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    picture.setPropertyValue("AnchorType", AT_PARAGRAPH)
    picture.setSize(Size(1000, 1000))
    doc.getText().insertTextContent(paras[4].getEnd(), picture, False)

    sec_cur = doc.getText().createTextCursorByRange(paras[3].getStart())
    sec_cur.gotoRange(paras[3].getEnd(), True)
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName("ProbeSection")
    doc.getText().insertTextContent(sec_cur, section, True)

    index = doc.createInstance("com.sun.star.text.ContentIndex")
    doc.getText().insertTextContent(paras[0].getStart(), index, False)

    footnote_settings = doc.getFootnoteSettings()

    return [
        ("paragraph", paras[1]),
        ("words", portion),
        ("list_item", paras[2]),
        ("table", table),
        ("row", row),
        ("cell", cell),
        ("page_style", page_style),
        ("used_style", used_style),
        ("unused_style", unused_style),
        ("frame", frame),
        ("shape", shape),
        ("picture", picture),
        ("section", section),
        ("index", index),
        ("footnote_settings", footnote_settings),
    ]


def sample_writer_snapshot() -> WriterSnap:
    """Pure-Python Writer snapshot matching ``basic_document`` so unit tests can call every action without LibreOffice."""

    def para(text: str, style: str = "Text body", *, list_label: str = "", numbering: str = "") -> dict[str, Any]:
        return {
            "text": text,
            "ParaStyleName": style,
            "NumberingStyleName": numbering,
            "NumberingLevel": 0 if (list_label or numbering) else None,
            "ListLabelString": list_label,
            "PageDescName": None,
            "PageNumberOffset": None,
            "BreakType": "NONE",
            "runs": [("text", (), text)] if text else [],
            "anchored": [],
        }

    def table(
        name: str,
        cells: Sequence[tuple[str, str | list[dict[str, Any]]]],
        *,
        rows: int = 2,
        cols: int = 2,
    ) -> dict[str, Any]:
        row_prop = {
            "Height": 0,
            "IsAutoHeight": True,
            "SizeType": 0,
            "BackColor": -1,
            "BackTransparent": True,
            "IsSplitAllowed": True,
        }
        return {
            "table_name": name,
            "rows": rows,
            "cols": cols,
            "cell_names": tuple(cname for cname, _txt in cells),
            "Width": 10000,
            "HoriOrient": 6,
            "RepeatHeadline": False,
            "HeaderRowCount": 0,
            "TableColumnSeparators": (),
            "BreakType": "NONE",
            "PageDescName": None,
            "LeftMargin": 0,
            "RightMargin": 0,
            "TopMargin": 0,
            "BottomMargin": 0,
            "BackColor": -1,
            "BackTransparent": True,
            "KeepTogether": False,
            "Split": True,
            "row_props": [dict(row_prop) for _r in range(rows)],
            "cells": [
                (cname, {}, els if isinstance(els, list) else [para(els, "Standard")])
                for cname, els in cells
            ],
        }

    nested = table("NestedBudget", (("A1", "NestWord"),), rows=1, cols=1)
    themed_look = (("CharColor", ACCENT1_RGB), ("CharColorTheme", THEME_ACCENT1))
    heading_para = para("Quarterly Project Charter", "Heading 1")
    heading_para["runs"] = [("text", themed_look, "Quarterly Project Charter")]
    themed_body_para = para("The studio delivers crimson hardware on schedule.")
    themed_body_para["runs"] = [
        ("text", (), "The "),
        ("text", themed_look, "studio"),
        ("text", (), " delivers crimson hardware on schedule."),
    ]
    body: list[dict[str, Any]] = [
        heading_para,
        themed_body_para,
        para("Review the portal guide before launch."),
        para("Standard widget billing applies each quarter."),
        para("Secondary widget inspection follows delivery."),
        para("Confidentiality survives termination of this charter."),
        para("Payment terms follow standard invoicing."),
        para("Archive marker anchor stays intact."),
        para("Diagram preview accompanies this section."),
        para("Milestones and Schedules", "Heading 2"),
        para("Alpha bullet scope", "Standard", list_label="•", numbering="List 1"),
        para("Bravo bullet scope", "Standard", list_label="•", numbering="List 1"),
        para("First numbered phase", "Standard", list_label="1.", numbering="Numbering 123"),
        para("Second numbered phase", "Standard", list_label="1.", numbering="Numbering 123"),
        para("Transition paragraph between both tables."),
        table("ScheduleTable", (("A1", "Task"), ("B1", "Owner"), ("A2", "Design"), ("B2", "Nora"))),
        para("Closing summary for final approval."),
        table("BudgetTable", (("A1", "Item"), ("B1", "Cost"), ("A2", "Hosting"), ("B2", "Fifty"))),
        table("NestHost", (("A1", [nested]),), rows=1, cols=1),
        table(
            "CalcTable",
            (
                ("A1", "Qty"),
                ("B1", "Rate"),
                ("C1", "Total"),
                ("A2", "4252"),
                ("B2", "4242"),
                ("C2", "10"),
                ("A3", "Days"),
                ("B3", "3"),
                ("C3", "4"),
            ),
            rows=3,
            cols=3,
        ),
        para("Inline logo sits here."),
        para(""),
        para("See milestones heading link."),
        para("Appendix clause covers warranty\x00fn\x00 terms."),
        para("Reviewer thread sits on this sentence."),
        para("Section clause one applies to suppliers."),
        para("Section clause two applies to buyers."),
        para("Contents follow."),
        para("Contents", "Contents Heading"),
        para("Quarterly Project Charter\t1", "Contents 1"),
        para("Milestones and Schedules\t1", "Contents 2"),
        para("End of charter."),
    ]
    section_of = {
        "Section clause one applies to suppliers.": "CharterSection",
        "Section clause two applies to buyers.": "CharterSection",
        "Contents": "<index>",
        "Quarterly Project Charter\t1": "<index>",
        "Milestones and Schedules\t1": "<index>",
    }
    # A note's mark is a run holding the note's text.
    for block in body:
        for prefix, note in (
            ("Payment terms follow standard invoicing.", "Net thirty days from receipt."),
            ("Appendix clause covers warranty", "Warranty lasts two years."),
        ):
            if block.get("text", "").startswith(prefix):
                tail = " terms." if prefix.endswith("warranty") else ""
                head = block["text"].removesuffix(f"\x00fn\x00{tail}")
                block["text"] = f"{head}\x00fn\x00{tail}"
                block["runs"] = [("text", (), head), ("Footnote", note), *([("text", (), tail)] if tail else [])]
    for block in body:
        if block.get("table_name") == "CalcTable":
            block["cells"] = [
                (cname, {**cprops, "formula": "=<B2>+<C2>"} if cname == "A2" else {**cprops, "formula": ""}, els)
                for cname, cprops, els in block["cells"]
            ]
        elif "cells" not in block and "crimson" in block["text"]:
            # Keep the themed "studio" run and bold only "crimson".
            block["runs"] = [
                ("text", (), "The "),
                ("text", themed_look, "studio"),
                ("text", (), " delivers "),
                ("text", (("CharWeight", 150.0),), "crimson"),
                ("text", (), " hardware on schedule."),
            ]
        elif "cells" not in block and block["text"] == "See milestones heading link.":
            block["runs"] = [
                ("text", (), "See "),
                ("text", (("HyperLinkURL", "#Milestones and Schedules|outline"),), "milestones heading"),
                ("text", (), " link."),
            ]
    content_html = "".join(f"<p>{b['text']}</p>" for b in body if "cells" not in b)
    # Guard and unit tests call Action.make() on this snapshot without LibreOffice, so
    # remaining-action helpers succeed without moving a real view cursor.
    def page_styles() -> dict[str, dict[str, Any]]:
        return {"Standard": {"LeftMargin": 2000, "TextColumns": {"count": 1}}}

    def read(tool: str) -> dict[str, Any]:
        """The ``field_list`` and ``comment_list`` results for this snapshot."""
        if tool == "field_list":
            return {"status": "ok", "fields": snap["fields"]}
        listed: list[dict[str, Any]] = []
        for index, (author, content, parent, resolved, _marked, _is_range) in enumerate(snap["parts"]["comments"]):
            parent_name = next((c["name"] for c in listed if parent and (c["author"], c["content"]) == parent[:2]), "")
            listed.append(
                {
                    "name": f"Comment{index}",
                    "parent_name": parent_name,
                    "author": author,
                    "content": content,
                    "resolved": resolved,
                }
            )
        return {"status": "ok", "comments": listed}

    bob = ("Bob", "Please confirm wording", None, False, "thread sits", True)
    snap: WriterSnap = {
        "body": body,
        "body_sections": tuple(section_of.get(block.get("text", "")) for block in body),
        "body_starts_empty": False,
        "body_ends_empty": False,
        "header_table_kinds": {},
        "first_page_style": "Standard",
        "get_content": lambda: {"status": "ok", "content": content_html},
        "select_phrase": lambda _phrase, caret=False, after=False: True,
        "select_span": lambda _start, _end: True,
        "select_graphic": lambda _name: True,
        "select_empty": lambda: True,
        "style_import_path": lambda: "/tmp/agent-style-import.odt",
        "logo_url": "file:///tmp/logo-32.png",
        "read": read,
        # What ``field_list`` reports; a test shortens it to stand for a deletion.
        "fields": [{"id": 1, "content": "1", "location": "footer (page style 'Standard')"}],
        "own_color_chars": dict,
        "before_without_cells": lambda _table_name, _cell_names: None,
        "before_without_header_bookmarks": lambda _style: None,
        "parts": {
            "header": {
                "on": {"Standard": True},
                "props": {"Standard": {}},
                "regions": {"Standard/HeaderText": [para("Charter Header Banner", "Header")]},
                "objects": {},
            },
            "footer": {
                "on": {"Standard": True},
                "props": {"Standard": {}},
                "regions": {"Standard/FooterText": [para("Charter Footer Notice — Page ", "Footer")]},
                "objects": {},
            },
            "page": {"first": ("Standard", None), "styles": page_styles()},
            "notes": [
                ("Footnotes", "1", [para("Net thirty days from receipt.", "Footnote")]),
                ("Endnotes", "i", [para("Warranty lasts two years.", "Endnote")]),
            ],
            "note_settings": {"footnote": {}, "endnote": {}},
            "comments": [
                ("Alice", "Verify duration", None, False, "survives termination", True),
                bob,
                ("Carol", "Wording confirmed", bob[:3], False, "", True),
            ],
            "bookmarks": {"MarkerAnchor": (True, "marker anchor")},
            "sections": [{"IsVisible": True, "IsProtected": False, "TextColumns": {"count": 1}}],
            "section_names": {"CharterSection": {"password": False, "protected": False, "visible": True}},
            "index_marks": (),
            "index_list": (("toc", "Contents"),),
            "watermarks": (),
            "frames": [("AT_PARAGRAPH", {}, [para("Frame caption sits here.", "Standard")])],
            "graphics": [("CharterLogo", "AT_PARAGRAPH"), ("InlineLogo", "AS_CHARACTER")],
            "embedded": [],
            "shapes": (),
            "indexes": 1,
            "styles": {
                "ParagraphStyles": {
                    "Standard": {},
                    "Heading 1": {
                        "parent": "Standard",
                        "CharColor": ACCENT1_RGB,
                        "CharColorTheme": THEME_ACCENT1,
                    },
                    "Heading 2": {"parent": "Standard", "CharColor": 0},
                    "Heading 3": {"parent": "Heading", "CharColor": 0},
                    "Text body": {"parent": "Standard"},
                },
                "CharacterStyles": {"Emphasis": {"CharWeight": 150.0}},
                "PageStyles": {"Standard": {}, "Landscape": {}, "First Page": {}},
                "FrameStyles": {},
                "NumberingStyles": {},
            },
            "document": {"Title": "", "Subject": "", "Keywords": (), "Description": "", "custom": {}},
            "redlines": 0,
            "char_styles": (),
            "formulas": (),
        },
    }
    return snap


def _sync_sample_body_flags(snap: WriterSnap) -> WriterSnap:
    """Keep ``body_sections`` and empty-boundary flags aligned after a fixture reshapes ``body``."""
    body = snap["body"]
    snap["body_sections"] = (None,) * len(body)
    snap["body_starts_empty"] = bool(body) and "cells" not in body[0] and body[0]["text"] == "" and not body[0]["runs"]
    snap["body_ends_empty"] = bool(body) and "cells" not in body[-1] and body[-1]["text"] == "" and not body[-1]["runs"]
    return snap


def sample_writer_snapshot_for(action_name: str) -> WriterSnap:
    """Sample snapshot shaped like the fixture *action_name* needs, so ``make()`` can return a call."""
    snap = sample_writer_snapshot()
    if action_name == "replace the full document starting with a paragraph":
        snap["body"] = [snap["body"][1], snap["body"][2]]
        _clear_protected_parts(snap)
        return _sync_sample_body_flags(snap)
    if action_name == "replace the full document starting with a table":
        table = next(block for block in snap["body"] if block.get("table_name") == "ScheduleTable")
        snap["body"] = [table, snap["body"][1]]
        _clear_protected_parts(snap)
        return _sync_sample_body_flags(snap)
    if action_name == "replace the full document starting with a section":
        snap["body"] = [snap["body"][1], snap["body"][2]]
        _clear_protected_parts(snap)
        snap["parts"]["sections"] = [("LeadSec",)]
        return _sync_sample_body_flags(snap)
    if action_name == "insert text at the beginning into an empty paragraph":
        empty = dict(next(block for block in snap["body"] if block.get("text") == ""))
        empty["text"] = ""
        empty["runs"] = []
        snap["body"] = [empty, snap["body"][1]]
        return _sync_sample_body_flags(snap)
    if action_name == "insert text at the end into an empty paragraph":
        empty = dict(next(block for block in snap["body"] if block.get("text") == ""))
        empty["text"] = ""
        empty["runs"] = []
        snap["body"] = [snap["body"][1], empty]
        return _sync_sample_body_flags(snap)
    fixture = FIXTURE_KEYS.get(action_name)
    if fixture is not None:
        _shape_sample_for_fixture(snap, fixture)
    return snap


def _shape_sample_for_fixture(snap: WriterSnap, fixture: str) -> None:
    """Give the sample snapshot what the ``*_document`` builder of the same name adds."""
    parts = snap["parts"]

    def para_like(text: str, source: dict[str, Any], style: str) -> dict[str, Any]:
        return {**source, "text": text, "ParaStyleName": style, "runs": [("text", (), text)]}

    if fixture == "unshared_regions":
        for kind, prop in (("header", "Header"), ("footer", "Footer")):
            regions = parts[kind]["regions"]
            source = regions[f"Standard/{prop}Text"][0]
            for suffix in ("First", "Left"):
                regions[f"Standard/{prop}Text{suffix}"] = [para_like(f"{suffix} page {kind}", source, prop)]
    elif fixture == "footer_off":
        parts["footer"]["on"]["Standard"] = False
        parts["footer"]["regions"] = {}
    elif fixture == "footer_empty":
        parts["footer"]["regions"] = {}
    elif fixture == "watermark":
        parts["header"]["objects"] = {"Standard/HeaderText": (("shape", {"text": WATERMARK_TEXT}),)}
        parts["watermarks"] = (WATERMARK_TEXT,)
    elif fixture in ("stale_toc", "outline_link_toc"):
        if fixture == "stale_toc":
            snap["body"].append(para_like(STALE_HEADING, snap["body"][0], "Heading 1"))
            snap["body_sections"] = (*snap["body_sections"], None)
        else:
            row = next(block for block in snap["body"] if block.get("text", "").startswith("Quarterly Project Charter\t"))
            row["runs"] = [("text", (("HyperLinkURL", "#Quarterly Project Charter|outline"),), row["text"])]
    elif fixture == "password_section":
        parts["section_names"]["CharterSection"].update(password=True, protected=True)
    elif fixture == "workflow_comment":
        parts["comments"].append(("MCP-WORKFLOW", "status: drafting", None, False, "", False))
    else:
        assert fixture == "mcp_bookmark", fixture
        parts["bookmarks"][MCP_BOOKMARK_NAME] = (False, "")


def _clear_protected_parts(snap: WriterSnap) -> None:
    parts = snap["parts"]
    parts["comments"] = []
    parts["bookmarks"] = {}
    parts["notes"] = []
    parts["frames"] = []
    parts["graphics"] = []
    parts["embedded"] = []
    parts["sections"] = []


# --- Fresh-document heading style check (avoids snapshot style materialization) -

FRESH_HEADING_STYLES: tuple[str, ...] = (
    "Heading 1",
    "Heading 2",
    "Heading 3",
    "Heading 4",
    "Heading 5",
    "Heading 6",
)
FRESH_HEADING_PROPS: tuple[str, ...] = ("CharFontName", "CharHeight", "NumberingStyleName")


def heading_style_looks(doc: Any) -> dict[str, dict[str, Any]]:
    """Read font, size, and ``NumberingStyleName`` for ``Heading 1``..``Heading 6`` on *doc*.

    Call only after the edit finishes (or on a separate untouched fresh copy), because reading
    unmaterialized built-in heading styles beforehand causes LibreOffice to materialize them and
    hides HTML-import mutations of unmaterialized heading styles.
    """
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    out: dict[str, dict[str, Any]] = {}
    for name in FRESH_HEADING_STYLES:
        if fam.hasByName(name):
            st = fam.getByName(name)
            vals = st.getPropertyValues(FRESH_HEADING_PROPS)
            out[name] = {prop: val for prop, val in zip(FRESH_HEADING_PROPS, vals)}
    return out


def heading_style_differences(
    fresh_looks: Mapping[str, Mapping[str, Any]],
    edited_looks: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Compare ``Heading 1``..``Heading 6`` looks between an untouched fresh copy and an edited copy."""
    return roundtrip_differences(dict(fresh_looks), dict(edited_looks))


def check_fresh_heading_styles(
    ctx: Any,
    open_fresh: Callable[[], AbstractContextManager[Any]],
    action_name: str,
    args: dict[str, Any],
) -> list[Failure]:
    """Run ``apply_content`` with *args* in a fresh doc whose styles were never read, then compare Heading 1..6 against another fresh copy."""
    with open_fresh() as edited_doc:
        res = TestingFactory.execute_tool(edited_doc, ctx, "apply_content", args, doc_type="writer")
        if res.get("status") != "ok":
            return [Failure("landed", action_name, f"apply_content failed: {res!r}")]
        edited_looks = heading_style_looks(edited_doc)
    with open_fresh() as fresh_doc:
        fresh_looks = heading_style_looks(fresh_doc)
    diffs = heading_style_differences(fresh_looks, edited_looks)
    if diffs:
        return [Failure("neighbours", action_name, "\n".join(diffs))]
    return []
