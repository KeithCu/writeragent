# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer application adapter and starter edit actions for :mod:`tests.edit_checks`."""

from __future__ import annotations

import random
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks.core import Action, App, Call
from tests.writer.doc_builders import reloaded_as, reloaded_as_docx
from tests.writer.roundtrip import differences as roundtrip_differences, snapshot, visible

WriterSnap = dict[str, Any]

# Fields whose rendered presentation depends on layout, pagination, or wall-clock time.
_DYNAMIC_FIELDS = frozenset({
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
})
_COMMENT_PORTIONS = frozenset({"Annotation", "AnnotationEnd"})
_LAYOUT_PAGE_PROPS = ("Width", "Height", "IsLandscape", "LeftMargin", "RightMargin", "TopMargin", "BottomMargin")
_WORD_RE = re.compile(r"[A-Za-z]{4,}")


@dataclass(frozen=True)
class Allowed:
    """How many Writer body blocks may change, and which non-body parts may change."""

    replaced: int = 0
    added: int = 0
    removed: int = 0
    parts: frozenset[str] = frozenset()


NO_CHANGE = Allowed()


def _is_dynamic_field(services: Sequence[str]) -> bool:
    return bool(_DYNAMIC_FIELDS.intersection(services))


def _para_has_dynamic_tokens(raw_runs: Sequence[tuple[Any, ...]]) -> bool:
    for run in raw_runs:
        if run[0] == "Footnote":
            return True
        if run[0] == "TextField" and _is_dynamic_field(run[1]):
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
            if _is_dynamic_field(run[1]):
                chunks.append(f"\x00field:{','.join(run[1])}\x00")
            else:
                chunks.append(run[2])
        elif kind not in ("Ruby", "object", "Annotation", "AnnotationEnd"):
            chunks.append(run[1])
    return "".join(chunks).replace("\xa0", " ").rstrip(" \t")


def _norm_runs(vis_runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """Normalise visible runs: compare dynamic fields by identity, drop shifting footnote labels and comment markers."""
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
            services, shown, kprops = run[1], run[2], run[3]
            out.append(("TextField", services, None if _is_dynamic_field(services) else shown, kprops))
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
        para["NumberingLevel"] = raw_item["NumberingLevel"]
        para["ListLabelString"] = bool(raw_item["ListLabelString"])
        pdesc, poffset = _clean_page_desc(para.get("PageDescName"), para.get("PageNumberOffset"))
        if is_body_root and idx == 0:
            first_desc = (pdesc, poffset)
            pdesc, poffset = None, None
        para["PageDescName"] = pdesc
        para["PageNumberOffset"] = poffset
        if _para_has_dynamic_tokens(raw_item["runs"]):
            para["text"] = _rebuilt_para_text(raw_item["runs"])
        para["runs"] = _norm_runs(vis_item["runs"])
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
    frames = sorted(
        (
            (anchor, _norm_elements(r_els, v_els)[0])
            for (_name, anchor, r_els), (_va, v_els) in zip(raw["frames"], vis["frames"])
        ),
        key=repr,
    )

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
        "shapes": tuple(sorted(set(vis["shapes"]), key=repr)),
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


def _comparable_block(block: dict[str, Any]) -> dict[str, Any]:
    """Strip transient object names (Writer table names do not exist in ``.docx``)."""
    if "cells" not in block:
        return block
    out = {k: v for k, v in block.items() if k != "table_name"}
    out["cells"] = [(cname, cprops, [_comparable_block(e) for e in els]) for cname, cprops, els in block["cells"]]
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


def writer_save_differences(
    history: list[WriterSnap],
    initial_saved: WriterSnap,
    final_saved: WriterSnap,
) -> list[str]:
    """Compare *final_saved* against open *history* and *initial_saved*."""
    open_0 = history[0]
    open_final = history[-1]
    origins: list[int | None] = list(range(len(open_0["body"])))
    for prev, curr in zip(history, history[1:]):
        prev_cmp = [_comparable_block(b) for b in prev["body"]]
        curr_cmp = [_comparable_block(b) for b in curr["body"]]
        next_origins: list[int | None] = [None] * len(curr_cmp)
        for i, j in _lcs_pairs(prev_cmp, curr_cmp):
            next_origins[j] = origins[i]
        origins = next_origins

    init_saved_body = initial_saved["body"]
    if len(init_saved_body) == len(open_0["body"]):
        init_map = {i: i for i in range(len(init_saved_body))}
    else:
        init_map = dict(
            _lcs_pairs(
                [_block_text(b) for b in open_0["body"]],
                [_block_text(b) for b in init_saved_body],
            )
        )

    diffs: list[str] = []
    open_body = open_final["body"]
    saved_body = final_saved["body"]
    if len(saved_body) != len(open_body):
        diffs.append(
            f"body: length {len(open_body)} -> {len(saved_body)} "
            f"({[_block_text(b) for b in open_body]!r} -> {[_block_text(b) for b in saved_body]!r})"
        )
    else:
        for j, (open_block, saved_block) in enumerate(zip(open_body, saved_body)):
            orig_idx = origins[j]
            if orig_idx is not None and orig_idx in init_map:
                base_block = init_saved_body[init_map[orig_idx]]
                diffs.extend(
                    roundtrip_differences(
                        {f"body[{j}]": _comparable_block(base_block)},
                        {f"body[{j}]": _comparable_block(saved_block)},
                    )
                )
            elif _block_text(open_block) != _block_text(saved_block):
                diffs.append(f"body[{j}].text: {_block_text(open_block)!r} -> {_block_text(saved_block)!r}")

    for part_name, open_part in open_final["parts"].items():
        if open_part == open_0["parts"][part_name]:
            s_init = initial_saved["parts"][part_name]
            s_final = final_saved["parts"][part_name]
            if s_init != s_final:
                diffs.extend(roundtrip_differences({part_name: s_init}, {part_name: s_final}))
        elif part_name in ("header", "footer"):
            open_reg = {k: [_block_text(b) for b in els] for k, els in open_part["regions"].items()}
            saved_reg = {
                k: [_block_text(b) for b in els]
                for k, els in final_saved["parts"][part_name]["regions"].items()
            }
            if open_reg != saved_reg:
                diffs.extend(roundtrip_differences({f"{part_name}.regions": open_reg}, {f"{part_name}.regions": saved_reg}))
        elif part_name == "comments":
            saved_comments = final_saved["parts"]["comments"]
            if open_part != saved_comments:
                diffs.extend(roundtrip_differences({"comments": open_part}, {"comments": saved_comments}))
        elif part_name == "notes":
            open_notes = [
                (kind, [t.lstrip(" \t") if isinstance(t := _block_text(b), str) else t for b in els])
                for kind, _lbl, els in open_part
            ]
            saved_notes = [
                (kind, [t.lstrip(" \t") if isinstance(t := _block_text(b), str) else t for b in els])
                for kind, _lbl, els in final_saved["parts"]["notes"]
            ]
            if open_notes != saved_notes:
                diffs.extend(roundtrip_differences({"notes": open_notes}, {"notes": saved_notes}))

    return diffs


def writer_undo_cleared(result: dict[str, Any]) -> bool:
    """True when *result* warns that a Writer page-style mutation cleared the undo stack."""
    needle = "cleared the document's undo history"
    for key in ("warning", "message"):
        val = result.get(key)
        if isinstance(val, str) and (needle in val or PAGE_STYLE_UNDO_CLEARED_WARNING in val):
            return True
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        for item in warnings:
            text = item.get("message", "") if isinstance(item, dict) else str(item)
            if needle in text or PAGE_STYLE_UNDO_CLEARED_WARNING in text:
                return True
    return False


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


def _unique_word_candidates(view: WriterSnap) -> list[tuple[int, str]]:
    all_texts = _all_searchable_texts(view)
    comment_anchors = [anc for _auth, _cnt, _rep, anc, _rng in view["parts"]["comments"] if anc]
    candidates: list[tuple[int, str]] = []
    for idx, block in enumerate(view["body"]):
        if "cells" in block or "\x00" in block["text"]:
            continue
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if sum(text.count(word) for text in all_texts) != 1:
                continue
            if any(word in anc or anc in word for anc in comment_anchors):
                continue
            candidates.append((idx, word))
    return candidates


def _make_replace_word(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _unique_word_candidates(view)
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    replacement = f"{word}Edited{rng.randrange(100, 999)}"
    expected_text = view["body"][target_idx]["text"].replace(word, replacement, 1)

    def landed(_before: WriterSnap, after: WriterSnap) -> bool:
        return (
            target_idx < len(after["body"])
            and "cells" not in after["body"][target_idx]
            and after["body"][target_idx]["text"] == expected_text
        )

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

    def landed(_before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        cells = after["body"][table_idx]["cells"]
        if cell_pos >= len(cells) or cells[cell_pos][0] != cell_name:
            return False
        els = cells[cell_pos][2]
        return len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text

    return Call(
        args={"name": table_block["table_name"], "cell": cell_name, "text": new_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_set_header_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = view["first_page_style"] or "Standard"
    new_text = f"Updated header {rng.randrange(1000, 9999)}"
    region_key = f"{style}/HeaderText"

    def landed(_before: WriterSnap, after: WriterSnap) -> bool:
        regions = after["parts"]["header"]["regions"]
        els = regions.get(region_key)
        return bool(els) and len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text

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
