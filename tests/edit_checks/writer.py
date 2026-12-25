# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer application adapter and starter edit actions for :mod:`tests.edit_checks`."""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

import uno
from com.sun.star.awt import Size
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.framework.i18n import _
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import TestingFactory
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks.core import Action, App, Call
from tests.edit_checks.writer_actions import (
    Allowed,
    NO_CHANGE,
    WriterSnap,
    all_searchable_texts,
    comparable_block,
    make_add_comment,
    make_add_paragraph_after,
    make_replace_word,
    make_set_header_text,
    make_set_table_cell,
)
from tests.testing_utils import logo_32_path
from tests.writer.doc_builders import (
    add_comment,
    add_range_bookmark,
    body_paragraphs,
    clear_bookmarks,
    insert_named_table,
    reloaded_as,
    reloaded_as_docx,
    seed_styled_body,
)
from tests.writer.roundtrip import (
    differences as roundtrip_differences,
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
_LAYOUT_PAGE_PROPS = ("Width", "Height", "IsLandscape", "LeftMargin", "RightMargin", "TopMargin", "BottomMargin")
_SAVE_MARKER_RE = re.compile(r"\x00[^\x00]*\x00")
_SAVE_WORD_RE = re.compile(r"\w+")
_DIGITS_RE = re.compile(r"\d+")
_LOWER_RE = re.compile(r"[a-z]+")
_UPPER_RE = re.compile(r"[A-Z]+")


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
            pdesc, _unused = _clean_page_desc(tbl.get("PageDescName"))
            if is_body_root and idx == 0:
                first_desc = (pdesc, None)
                pdesc = None
            tbl["PageDescName"] = pdesc
            tbl["cells"] = [
                (
                    cname,
                    cprops,
                    _norm_elements(r_cell_els, v_cell_els, dedup_anchored=dedup_anchored)[0],
                )
                for (_rn, _rt, _rc, r_cell_els), (cname, cprops, v_cell_els) in zip(raw_item["cells"], vis_item["cells"])
            ]
            out.append(tbl)
            continue

        para = dict(vis_item)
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
        if dedup_anchored:
            para["anchored"] = sorted(set(para["anchored"]), key=repr)
        out.append(para)
    return out, first_desc


def normalise_raw_snapshot(raw: dict[str, Any], vis: dict[str, Any]) -> WriterSnap:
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
    # Project each frame directly from its own raw elements because visible() sorts frames by content.
    frames = sorted(
        (
            (anchor, _norm_elements(r_els, visible_elements(r_els))[0])
            for _name, anchor, r_els in raw["frames"]
        ),
        key=repr,
    )
    # Header/footer shapes repeat once per page so non-AT_PAGE shapes are deduplicated; AT_PAGE shapes keep multiplicity.
    at_page_shapes = [s for s in vis["shapes"] if s[1] == "AT_PAGE"]
    other_shapes = set(s for s in vis["shapes"] if s[1] != "AT_PAGE")

    parts: dict[str, Any] = {
        "header": {
            "on": {s: ps["HeaderIsOn"] for s, ps in page_styles.items()},
            "regions": header_regions,
        },
        "footer": {
            "on": {s: ps["FooterIsOn"] for s, ps in page_styles.items()},
            "regions": footer_regions,
        },
        "page": {
            "first": (first_style, first_offset),
            "styles": {s: {p: ps[p] for p in _LAYOUT_PAGE_PROPS} for s, ps in page_styles.items()},
        },
        "notes": notes,
        "comments": raw["comments"],
        "bookmarks": raw["bookmarks"],
        "sections": vis["sections"],
        "frames": frames,
        "graphics": vis["graphics"],
        "embedded": vis["embedded"],
        "shapes": tuple(sorted([*at_page_shapes, *other_shapes], key=repr)),
        "indexes": vis["indexes"],
        "redlines": raw["redlines"],
    }
    return {
        "body": body,
        "first_page_style": first_style,
        "parts": parts,
    }


def writer_snapshot(doc: Any) -> WriterSnap:
    """Take a Writer snapshot normalised against layout, numbering, and multi-page header false alarms."""
    raw = snapshot(doc)
    return normalise_raw_snapshot(raw, visible(raw))


def writer_prepare_view(ctx: Any, doc: Any, snap: WriterSnap) -> WriterSnap:
    """Attach a lazy ``get_content`` reader to a shallow copy of *snap* for action makers."""
    cache: list[dict[str, Any]] = []

    def _get_content() -> dict[str, Any]:
        if not cache:
            cache.append(TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer"))
        return cache[0]

    view = dict(snap)
    view["get_content"] = _get_content
    return view


def _block_text(block: dict[str, Any]) -> Any:
    if "cells" not in block:
        return block["text"]
    return ("table", tuple((cname, tuple(_block_text(e) for e in els)) for cname, _cprops, els in block["cells"]))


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
            if i < m and d < allowed.removed:
                nxt = (r, a, d + 1)
                if i + 1 > frontier.get(nxt, -1):
                    frontier[nxt] = i + 1
    return False


def writer_differences(before: WriterSnap, after: WriterSnap, allowed: Allowed | None = None) -> list[str]:
    """Return differences between *before* and *after* outside *allowed*."""
    rule = NO_CHANGE if allowed is None else allowed
    diffs: list[str] = []

    b_body = [comparable_block(b) for b in before["body"]]
    a_body = [comparable_block(b) for b in after["body"]]
    if not _body_fits(b_body, a_body, rule):
        diffs.extend(roundtrip_differences({"body": b_body}, {"body": a_body}))

    for part_name, b_val in before["parts"].items():
        if part_name in rule.parts:
            continue
        a_val = after["parts"][part_name]
        if b_val != a_val:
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
    with reloaded_as_docx(ctx, doc) as docx_doc:
        out[".docx"] = writer_snapshot(docx_doc)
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


def writer_save_differences(
    history: list[WriterSnap],
    initial_saved: WriterSnap,
    final_saved: WriterSnap,
) -> list[str]:
    """Compare the saved-file delta (initial -> final) against the open-document delta (history[0] -> history[-1])."""
    open_0 = history[0]
    open_final = history[-1]
    diffs: list[str] = []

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

    for part_name, open_part in open_final["parts"].items():
        open_init_part = open_0["parts"][part_name]
        s_init = initial_saved["parts"][part_name]
        s_final = final_saved["parts"][part_name]
        if open_part == open_init_part:
            if s_init != s_final:
                diffs.extend(roundtrip_differences({part_name: s_init}, {part_name: s_final}))
        elif part_name in ("header", "footer"):
            o0_set, o1_set = _region_text_set(open_init_part), _region_text_set(open_part)
            s0_set, s1_set = _region_text_set(s_init), _region_text_set(s_final)
            o_rem, o_add = sorted(o0_set - o1_set, key=repr), sorted(o1_set - o0_set, key=repr)
            s_rem, s_add = sorted(s0_set - s1_set, key=repr), sorted(s1_set - s0_set, key=repr)
            if o_rem or o_add or s_rem or s_add:
                diffs.extend(_save_delta_diffs(part_name, o_rem, o_add, s_rem, s_add))
            elif s_final == s_init:
                diffs.append(f"{part_name}: open document changed but saved file matched unedited baseline")
        elif part_name == "comments":
            o_rem, o_add = _counter_delta(open_init_part, open_part)
            s_rem, s_add = _counter_delta(s_init, s_final)
            diffs.extend(_save_delta_diffs("comments", o_rem, o_add, s_rem, s_add))
        elif part_name == "notes":
            o_rem, o_add = _notes_delta(open_init_part, open_part)
            s_rem, s_add = _notes_delta(s_init, s_final)
            diffs.extend(_save_delta_diffs("notes", o_rem, o_add, s_rem, s_add))
        else:
            if s_final == s_init:
                diffs.append(f"{part_name}: open document changed but saved file matched unedited baseline")

    return diffs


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
    prepare_view=writer_prepare_view,
)


# --- Basic Writer document fixture ------------------------------------------


def _wipe_writer_doc(doc: Any) -> None:
    """Clear every object, note, annotation, bookmark, direct override, and header/footer from *doc*."""
    annotations: list[Any] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        if fld.supportsService("com.sun.star.text.textfield.Annotation"):
            annotations.append(fld)
    for fld in annotations:
        fld.getAnchor().getText().removeTextContent(fld)

    for notes in (doc.getFootnotes(), doc.getEndnotes()):
        while notes.getCount() > 0:
            notes.getByIndex(0).dispose()

    clear_bookmarks(doc)

    for collection in (doc.getGraphicObjects(), doc.getTextFrames(), doc.getTextTables()):
        while collection.getCount() > 0:
            collection.getByIndex(0).dispose()

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    for flag, region_prop in (("HeaderIsOn", "HeaderText"), ("FooterIsOn", "FooterText")):
        if page_style.getPropertyValue(flag) is True:
            region = page_style.getPropertyValue(region_prop)
            reg_cur = region.createTextCursor()
            reg_cur.gotoStart(False)
            reg_cur.gotoEnd(True)
            reg_cur.setString("")

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.setPropertyValue("NumberingStyleName", "")
    for prop in (
        "ParaBottomMargin",
        "CharWeight",
        "CharHeight",
        "CharColor",
        "HyperLinkURL",
        "BreakType",
        "PageDescName",
        "PageNumberOffset",
    ):
        cur.setPropertyToDefault(prop)


def _select_phrase(text_obj: Any, para: Any, phrase: str) -> Any:
    start = para.getString().index(phrase)
    cur = text_obj.createTextCursorByRange(para.getStart())
    cur.goRight(start, False)
    cur.goRight(len(phrase), True)
    return cur


def basic_document(doc: Any) -> None:
    """Populate *doc* with short, unique elements covering all Writer edit actions.

    Includes headings, paragraphs (bold word, hyperlink, repeated word for replace-all),
    bulleted and numbered lists, two tables with text between them, a header and a footer
    with a page number, a footnote, a comment, a bookmark, and an embedded picture.
    """
    _wipe_writer_doc(doc)
    seed_styled_body(
        doc,
        [
            ("Heading 1", "Quarterly Project Charter"),
            ("Text body", "The studio delivers crimson hardware on schedule."),
            ("Text body", "Review the portal guide before launch."),
            ("Text body", "Standard widget billing applies each quarter."),
            ("Text body", "Secondary widget inspection follows delivery."),
            ("Text body", "Confidentiality survives termination of this charter."),
            ("Text body", "Payment terms follow standard invoicing."),
            ("Text body", "Archive marker anchor stays intact."),
            ("Text body", "Diagram preview accompanies this section."),
            ("Heading 2", "Milestones and Schedules"),
            ("Standard", "Alpha bullet scope"),
            ("Standard", "Bravo bullet scope"),
            ("Standard", "First numbered phase"),
            ("Standard", "Second numbered phase"),
            ("Text body", "Transition paragraph between both tables."),
            ("Text body", "Closing summary for final approval."),
        ],
    )
    text = doc.getText()
    paras = body_paragraphs(text)

    # Bold word ("crimson") in paragraph 1.
    _select_phrase(text, paras[1], "crimson").setPropertyValue("CharWeight", 150.0)

    # Hyperlink ("portal guide") in paragraph 2.
    _select_phrase(text, paras[2], "portal guide").setPropertyValue("HyperLinkURL", "https://example.com/portal")

    # Range comment on paragraph 5.
    add_comment(doc, _select_phrase(text, paras[5], "survives termination"), "Alice", "Verify duration")

    # Footnote on paragraph 6.
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(paras[6].getEnd(), footnote, False)
    footnote.getText().setString("Net thirty days from receipt.")

    # Range bookmark on paragraph 7.
    bm_cur = _select_phrase(text, paras[7], "marker anchor")
    add_range_bookmark(doc, text, bm_cur.getStart(), bm_cur.getEnd(), "MarkerAnchor")

    # Picture anchored to paragraph 8.
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
    pic.setSize(Size(1200, 1200))
    text.insertTextContent(paras[8].getEnd(), pic, False)
    pic.setName("CharterLogo")

    # Bulleted list on paragraphs 10 and 11; numbered list on paragraphs 12 and 13.
    for list_para in (paras[10], paras[11]):
        list_para.setPropertyValue("NumberingStyleName", "List 1")
    for list_para in (paras[12], paras[13]):
        list_para.setPropertyValue("NumberingStyleName", "Numbering 123")

    # Two 2x2 tables with paragraph 14 between them.
    insert_named_table(
        doc,
        "ScheduleTable",
        2,
        2,
        {"A1": "Task", "B1": "Owner", "A2": "Design", "B2": "Nora"},
        at=paras[14].getStart(),
    )
    insert_named_table(
        doc,
        "BudgetTable",
        2,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "Hosting", "B2": "Fifty"},
        at=paras[15].getStart(),
    )

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    if page_style.getPropertyValue("HeaderIsOn") is not True:
        page_style.setPropertyValue("HeaderIsOn", True)
    page_style.getPropertyValue("HeaderText").setString("Charter Header Banner")

    if page_style.getPropertyValue("FooterIsOn") is not True:
        page_style.setPropertyValue("FooterIsOn", True)
    footer_text = page_style.getPropertyValue("FooterText")
    footer_text.setString("Charter Footer Notice — Page ")
    page_num = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    footer_text.insertTextContent(footer_text.getEnd(), page_num, False)

    doc.getUndoManager().clear()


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


REPLACE_WORD = Action("replace_word", "apply_content", "text", make_replace_word)
ADD_PARAGRAPH = Action("add_paragraph", "apply_content", "text", make_add_paragraph_after)
SET_TABLE_CELL = Action("set_table_cell", "table_set_cell", "tables", make_set_table_cell)
SET_HEADER_TEXT = Action("set_header_text", "page_set_header_footer_text", "page", make_set_header_text)
ADD_COMMENT = Action("add_comment", "comment_add", "comments", make_add_comment)
REFUSED_CALL = Action("refused_missing_search", "apply_content", "text", _make_refused_call)

WRITER_ACTIONS: tuple[Action[WriterSnap, Allowed], ...] = (
    REPLACE_WORD,
    ADD_PARAGRAPH,
    SET_TABLE_CELL,
    SET_HEADER_TEXT,
    ADD_COMMENT,
    REFUSED_CALL,
)
