# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer application adapter and starter edit actions for :mod:`tests.edit_checks`."""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from plugin.framework.i18n import _
from plugin.framework.uno_context import enum_has_more
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks.core import Action, App, Call, CheckName
from tests.writer.doc_builders import (
    add_comment,
    body_elements,
    body_paragraphs,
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

WriterSnap = dict[str, Any]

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
_WORD_RE = re.compile(r"[A-Za-z]{4,}")
_SAVE_MARKER_RE = re.compile(r"\x00[^\x00]*\x00")
_SAVE_WORD_RE = re.compile(r"\w+")
_DIGITS_RE = re.compile(r"\d+")
_LOWER_RE = re.compile(r"[a-z]+")
_UPPER_RE = re.compile(r"[A-Z]+")


@dataclass(frozen=True)
class Allowed:
    """How many Writer body blocks may change, and which non-body parts may change."""

    replaced: int = 0
    added: int = 0
    removed: int = 0
    parts: frozenset[str] = frozenset()


NO_CHANGE = Allowed()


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


def _comparable_block(block: dict[str, Any], *, for_save: bool = False) -> dict[str, Any]:
    """Strip transient names (table names, and .docx numbering style names during save checks)."""
    if "cells" not in block:
        # LibreOffice assigns synthetic WWNumN numbering style names on .docx reload, which can shift if lists change.
        if for_save and "NumberingStyleName" in block:
            return {k: v for k, v in block.items() if k != "NumberingStyleName"}
        return block
    out = {k: v for k, v in block.items() if k != "table_name"}
    out["cells"] = [
        (cname, cprops, [_comparable_block(e, for_save=for_save) for e in els])
        for cname, cprops, els in block["cells"]
    ]
    return out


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

    b_body = [_comparable_block(b) for b in before["body"]]
    a_body = [_comparable_block(b) for b in after["body"]]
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
    b_cmp = [_comparable_block(b, for_save=True) for b in before]
    a_cmp = [_comparable_block(b, for_save=True) for b in after]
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
    b_cmp = [(kind, [_comparable_block(b, for_save=True) for b in els]) for kind, _lbl, els in before]
    a_cmp = [(kind, [_comparable_block(b, for_save=True) for b in els]) for kind, _lbl, els in after]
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
)


# --- Starter Writer actions -------------------------------------------------


def _all_searchable_texts(view: WriterSnap) -> list[str]:
    texts: list[str] = []
    for block in view["body"]:
        if "cells" in block:
            for _cname, _cprops, els in block["cells"]:
                texts.extend(e["text"] for e in els if "cells" not in e)
        else:
            texts.append(block["text"])
    for _kind, _lbl, els in view["parts"]["notes"]:
        texts.extend(e["text"] for e in els if "cells" not in e)
    for region_part in ("header", "footer"):
        for els in view["parts"][region_part]["regions"].values():
            texts.extend(e["text"] for e in els if "cells" not in e)
    return texts


def _field_spans(runs: Sequence[tuple[Any, ...]]) -> list[tuple[int, int]]:
    """Character ``(start, end)`` spans of ``TextField`` runs within a paragraph's text."""
    spans: list[tuple[int, int]] = []
    pos = 0
    for run in runs:
        kind = run[0]
        if kind == "text":
            pos += len(run[2])
        elif kind == "TextField":
            shown = run[2]
            if isinstance(shown, str) and shown:
                spans.append((pos, pos + len(shown)))
                pos += len(shown)
        elif kind not in ("Ruby", "object") and len(run) > 1 and isinstance(run[1], str):
            pos += len(run[1])
    return spans


def _unique_word_candidates(view: WriterSnap) -> list[tuple[int, str]]:
    all_texts = _all_searchable_texts(view)
    comment_anchors = [anc for _auth, _cnt, _rep, anc, _rng in view["parts"]["comments"] if anc]
    candidates: list[tuple[int, str]] = []
    for idx, block in enumerate(view["body"]):
        # Skip tables and paragraphs with footnotes/dynamic fields (\x00 markers) so search targets plain body text.
        if "cells" in block or "\x00" in block["text"]:
            continue
        field_spans = _field_spans(block["runs"])
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if sum(text.count(word) for text in all_texts) != 1:
                continue
            # LibreOffice search cannot match text inside or across a TextField run.
            if any(match.start() < end and start < match.end() for start, end in field_spans):
                continue
            # Avoid words inside comment anchors so replacing a word does not disturb or drop the comment.
            if any(word in anc or anc in word for anc in comment_anchors):
                continue
            candidates.append((idx, word))
    return candidates


def _expected_replaced_runs(
    runs: Sequence[tuple[Any, ...]], word: str, replacement: str
) -> list[tuple[Any, ...]] | None:
    replaced = False
    out: list[tuple[Any, ...]] = []
    for run in runs:
        if not replaced and run[0] == "text" and word in run[2]:
            out.append(("text", run[1], run[2].replace(word, replacement, 1)))
            replaced = True
        else:
            out.append(run)
    return out if replaced else None


def _make_replace_word(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _unique_word_candidates(view)
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    replacement = f"{word}Edited{rng.randrange(100, 999)}"
    expected_text = view["body"][target_idx]["text"].replace(word, replacement, 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if target_idx >= len(after["body"]) or "cells" in after["body"][target_idx]:
            return False
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        if after_para["text"] != expected_text:
            return False
        if {k: v for k, v in before_para.items() if k not in ("text", "runs")} != {
            k: v for k, v in after_para.items() if k not in ("text", "runs")
        }:
            return False
        expected_runs = _expected_replaced_runs(before_para["runs"], word, replacement)
        if expected_runs is not None:
            return after_para["runs"] == expected_runs
        before_non_text = [r for r in before_para["runs"] if r[0] != "text"]
        after_non_text = [r for r in after_para["runs"] if r[0] != "text"]
        before_looks = {r[1] for r in before_para["runs"] if r[0] == "text"}
        after_looks = {r[1] for r in after_para["runs"] if r[0] == "text"}
        return before_non_text == after_non_text and after_looks <= before_looks

    return Call(
        args={"target": "search", "old_content": word, "content": replacement},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_add_paragraph(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    all_texts = _all_searchable_texts(view)
    candidates = [
        (idx, block["text"])
        for idx, block in enumerate(view["body"])
        if "cells" not in block
        and block["text"]
        and "\x00" not in block["text"]
        # Skip list items because inserting after one inherits list numbering instead of adding a plain paragraph.
        and not block["ListLabelString"]
        and sum(text.count(block["text"]) for text in all_texts) == 1
    ]
    if not candidates:
        return None
    target_idx, anchor_text = rng.choice(candidates)
    added_text = f"Inserted paragraph {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        insert_idx = target_idx + 1
        return (
            len(after["body"]) == len(before["body"]) + 1
            and insert_idx < len(after["body"])
            and "cells" not in after["body"][insert_idx]
            and after["body"][insert_idx]["text"] == added_text
        )

    return Call(
        args={
            "target": "search",
            "position": "after",
            "old_content": anchor_text,
            "content": f"<p>{added_text}</p>",
        },
        allowed=Allowed(added=1),
        landed=landed,
    )


def _make_set_table_cell(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = [
        (idx, block)
        for idx, block in enumerate(view["body"])
        if "cells" in block and block["cells"] and block.get("table_name")
    ]
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    cell_pos = rng.randrange(len(table_block["cells"]))
    cell_name = table_block["cells"][cell_pos][0]
    new_text = f"CellVal {rng.randrange(100, 999)}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        before_tbl = _comparable_block(before["body"][table_idx])
        after_tbl = _comparable_block(after["body"][table_idx])
        b_cells = before_tbl["cells"]
        a_cells = after_tbl["cells"]
        if len(b_cells) != len(a_cells) or cell_pos >= len(a_cells) or a_cells[cell_pos][0] != cell_name:
            return False
        if {k: v for k, v in before_tbl.items() if k != "cells"} != {
            k: v for k, v in after_tbl.items() if k != "cells"
        }:
            return False
        els = a_cells[cell_pos][2]
        if not (len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text):
            return False
        for idx, (b_cell, a_cell) in enumerate(zip(b_cells, a_cells)):
            if idx == cell_pos:
                if b_cell[:2] != a_cell[:2]:
                    return False
            elif b_cell != a_cell:
                return False
        return True

    return Call(
        args={"name": table_block["table_name"], "cell": cell_name, "text": new_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_set_header_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = view["first_page_style"] or "Standard"
    new_text = f"Updated header {rng.randrange(1000, 9999)}"
    region_key = f"{style}/HeaderText"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_hdr = before["parts"]["header"]
        after_hdr = after["parts"]["header"]
        els = after_hdr["regions"].get(region_key)
        if not (bool(els) and len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text):
            return False
        if {k: v for k, v in before_hdr["on"].items() if k != style} != {
            k: v for k, v in after_hdr["on"].items() if k != style
        }:
            return False
        prefix = f"{style}/"
        return {k: v for k, v in before_hdr["regions"].items() if not k.startswith(prefix)} == {
            k: v for k, v in after_hdr["regions"].items() if not k.startswith(prefix)
        }

    return Call(
        args={"style": style, "region": "header", "content": f"<p>{new_text}</p>"},
        allowed=Allowed(parts=frozenset({"header"})),
        landed=landed,
    )


def _make_add_comment(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _unique_word_candidates(view)
    if not candidates:
        return None
    _idx, word = rng.choice(candidates)
    note = f"Comment note {rng.randrange(1000, 9999)}"
    author = "Reviewer"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_comments = before["parts"]["comments"]
        after_comments = after["parts"]["comments"]
        return len(after_comments) == len(before_comments) + 1 and (author, note, False, word, True) in after_comments

    return Call(
        args={"search": word, "content": note, "author": author},
        allowed=Allowed(parts=frozenset({"comments"})),
        landed=landed,
    )


def _make_refused_call(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    all_texts = "\n".join(_all_searchable_texts(view))
    missing = f"missing_needle_{rng.randrange(10000, 99999)}"
    while missing in all_texts:
        missing = f"missing_needle_{rng.randrange(10000, 99999)}"
    return Call(
        args={"target": "search", "old_content": missing, "content": "unused"},
        allowed=NO_CHANGE,
        landed=lambda _before, _after: False,
        expect_refused=True,
    )


REPLACE_WORD = Action("replace_word", "apply_content", "text", _make_replace_word)
ADD_PARAGRAPH = Action("add_paragraph", "apply_content", "text", _make_add_paragraph)
SET_TABLE_CELL = Action("set_table_cell", "table_set_cell", "tables", _make_set_table_cell)
SET_HEADER_TEXT = Action("set_header_text", "page_set_header_footer_text", "page", _make_set_header_text)
ADD_COMMENT = Action("add_comment", "comment_add", "comments", _make_add_comment)
REFUSED_CALL = Action("refused_missing_search", "apply_content", "text", _make_refused_call)

WRITER_ACTIONS: tuple[Action[WriterSnap, Allowed], ...] = (
    REPLACE_WORD,
    ADD_PARAGRAPH,
    SET_TABLE_CELL,
    SET_HEADER_TEXT,
    ADD_COMMENT,
    REFUSED_CALL,
)

# Known product failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite until removed.
WRITER_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("add_comment", "undo"): "comment_add inserts a range annotation without an undo group, leaving two undo steps",
}


def _wipe_fixture_residue(doc: Any, default_left_margin: int | None) -> None:
    """Clear comments, footnotes, direct formatting, and page-margin drift before re-seeding *doc*."""
    annotations: list[Any] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        if fld.supportsService("com.sun.star.text.textfield.Annotation"):
            annotations.append(fld)
    for fld in annotations:
        fld.getAnchor().getText().removeTextContent(fld)

    notes = doc.getFootnotes()
    while notes.getCount() > 0:
        notes.getByIndex(0).dispose()

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.setPropertyValue("NumberingStyleName", "")
    cur.setPropertyToDefault("ParaBottomMargin")
    cur.setPropertyToDefault("CharWeight")
    cur.setPropertyToDefault("CharHeight")

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    if default_left_margin is not None and int(page_style.getPropertyValue("LeftMargin")) != default_left_margin:
        page_style.setPropertyValue("LeftMargin", default_left_margin)


def build_writer_fixture(
    doc: Any,
    *,
    with_header: bool = True,
    default_left_margin: int | None = None,
) -> None:
    """Populate *doc* with a heading, styled paragraphs (one bold word), list, table, footnote, comment, and header."""
    _wipe_fixture_residue(doc, default_left_margin)
    seed_styled_body(
        doc,
        [
            ("Heading 1", "Service Agreement"),
            ("Text body", "The vendor delivers alpha hardware on schedule."),
            ("Text body", "Payment terms follow standard billing."),
            ("Text body", "Confidentiality survives termination of this contract."),
            ("Standard", "First milestone deliverable"),
            ("Standard", "Second milestone deliverable"),
            ("Text body", "Signed by both parties."),
        ],
    )
    paras = body_paragraphs(doc.getText())

    # Bold "alpha" in paragraph 1.
    bold_start = paras[1].getString().index("alpha")
    bold_cur = doc.getText().createTextCursorByRange(paras[1].getStart())
    bold_cur.goRight(bold_start, False)
    bold_cur.goRight(len("alpha"), True)
    bold_cur.setPropertyValue("CharWeight", 150.0)

    # Footnote on paragraph 2.
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(paras[2].getEnd(), footnote, False)
    footnote.getText().setString("Net thirty days from invoice.")

    # Range comment on paragraph 3.
    phrase = "survives termination"
    comment_start = paras[3].getString().index(phrase)
    comment_cur = doc.getText().createTextCursorByRange(paras[3].getStart())
    comment_cur.goRight(comment_start, False)
    comment_cur.goRight(len(phrase), True)
    add_comment(doc, comment_cur, "Alice", "Check duration")

    # Numbered list on paragraphs 4 and 5.
    for list_para in (paras[4], paras[5]):
        list_para.setPropertyValue("NumberingStyleName", "Numbering 123")

    # Table before the closing paragraph.
    closing_el = body_elements(doc.getText())[6]
    insert_named_table(
        doc,
        "ScheduleTable",
        2,
        2,
        {"A1": "Phase", "B1": "Status", "A2": "Design", "B2": "Pending"},
        at=closing_el.getStart(),
    )

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    if with_header:
        page_style.setPropertyValue("HeaderIsOn", True)
        header_text = page_style.getPropertyValue("HeaderText")
        header_text.setString("Project Header — Page ")
        page_num = doc.createInstance("com.sun.star.text.textfield.PageNumber")
        header_text.insertTextContent(header_text.getEnd(), page_num, False)
    elif page_style.getPropertyValue("HeaderIsOn") is True:
        page_style.setPropertyValue("HeaderIsOn", False)

    doc.getUndoManager().clear()


def make_writer_preparer(doc: Any) -> Callable[[], None]:
    """Capture *doc*'s default page margin once and return a repeatable fixture resetter."""
    std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    default_left = int(std_page.getPropertyValue("LeftMargin"))
    return lambda: build_writer_fixture(doc, default_left_margin=default_left)


def sample_writer_snapshot() -> WriterSnap:
    """Pure-Python Writer snapshot matching the fixture shape so unit tests can call actions without LibreOffice."""

    def para(text: str, style: str = "Text body", *, list_label: str = "") -> dict[str, Any]:
        return {
            "text": text,
            "ParaStyleName": style,
            "NumberingStyleName": "Numbering 123" if list_label else "",
            "NumberingLevel": 0 if list_label else None,
            "ListLabelString": list_label,
            "PageDescName": None,
            "PageNumberOffset": None,
            "runs": [("text", (), text)] if text else [],
            "anchored": [],
        }

    table = {
        "table_name": "ScheduleTable",
        "rows": 2,
        "cols": 2,
        "cell_names": ("A1", "B1", "A2", "B2"),
        "Width": 10000,
        "HoriOrient": 6,
        "RepeatHeadline": False,
        "HeaderRowCount": 0,
        "TableColumnSeparators": (),
        "BreakType": "NONE",
        "PageDescName": None,
        "cells": [
            (cname, {}, [para(txt, "Standard")])
            for cname, txt in (("A1", "Phase"), ("B1", "Status"), ("A2", "Design"), ("B2", "Pending"))
        ],
    }
    return {
        "body": [
            para("Service Agreement", "Heading 1"),
            para("The vendor delivers alpha hardware on schedule."),
            para("Payment terms follow standard billing."),
            para("Confidentiality survives termination of this contract."),
            para("First milestone deliverable", "Standard", list_label="1."),
            para("Second milestone deliverable", "Standard", list_label="1."),
            table,
            para("Signed by both parties."),
        ],
        "first_page_style": "Standard",
        "parts": {
            "header": {
                "on": {"Standard": True},
                "regions": {"Standard/HeaderText": [para("Project Header — Page ", "Header")]},
            },
            "footer": {"on": {"Standard": False}, "regions": {}},
            "page": {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 2000}}},
            "notes": [("Footnotes", "1", [para("Net thirty days from invoice.", "Footnote")])],
            "comments": [("Alice", "Check duration", False, "survives termination", True)],
            "bookmarks": {},
            "sections": [],
            "frames": [],
            "graphics": [],
            "embedded": [],
            "shapes": (),
            "indexes": 0,
            "redlines": 0,
        },
    }
