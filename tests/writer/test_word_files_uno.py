# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write over a folder of real Word files, set in ``WRITERAGENT_WORD_FILES``.

For every ``.docx`` in the folder, the whole document and then one paragraph of each kind are
read with ``get_content`` and written back unchanged with ``apply_content``. Each header and
footer that is on is read with ``page_get_header_footer_text`` and written back with
``page_set_header_footer_text``. Up to 60 table cells with text are read with ``table_get_cells``
and written back with ``table_set_cell``. A printed line per write says ``same``, ``hidden``
(only properties no reader can see changed), ``refused`` with the tool's code, ``FAILED`` with
an error the tool did not plan for, or ``VISIBLE`` with what changed. The test fails on those
last two. The files stay out of the repository: see docs/tests/word-files-round-trip.md.
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import tempfile
import unittest
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from plugin.framework.uno_context import uno_same
from plugin.testing_runner import native_test
from plugin.writer.page import REGION_PROPS, region_mirrors_shared
from plugin.writer.range_copy import region_shapes
from tests.writer.roundtrip import (
    SnapshotParts,
    _refresh_fields_and_layout,
    block_span_for,
    content_str,
    differences,
    rank_shape_zorders,
    snapshot,
    visible,
)
from tests.writer.test_corpus_uno import _opened, _tool

_PARAGRAPHS_PER_FILE = 8
_CELLS_PER_FILE = 60
_CELLS_PER_COMPARE = 15
_PAGE_NUMBER_SIGN = "#"
_HTML_TAG = re.compile(r"<[^>]+>")
_HTML_OBJECT = re.compile(r"<(img|table|span)\b", re.I)


def _paragraphs(elements: list[dict[str, Any]], place: str = "body") -> Iterator[tuple[str, dict[str, Any]]]:
    for item in elements:
        if "table" in item:
            for _name, _text, _props, inner in item["cells"]:
                yield from _paragraphs(inner, "cell")
        elif item["text"].strip():
            yield place, item


def _one_of_each_kind(snap: dict[str, Any]) -> list[tuple[str, str]]:
    """Place and text of the first paragraph of each style, list state, alignment and mix of runs."""
    found = list(_paragraphs(snap["body"]))
    picked: dict[tuple[Any, ...], tuple[str, str]] = {}
    for place, para in found:
        text = para["text"]
        # A search for text that stands in the document twice is refused as ambiguous.
        if sum(text in other["text"] for _place, other in found) > 1:
            continue
        runs = tuple(sorted({run[0] for run in para["runs"]}))
        looks = min(len({run[1] for run in para["runs"] if run[0] == "text"}), 3)
        kind = (place, para["ParaStyleName"], bool(para["ListLabelString"]), para["ParaAdjust"], runs, looks, "\t" in text)
        picked.setdefault(kind, (place, text))
    return list(picked.values())[:_PARAGRAPHS_PER_FILE]


def _at_most(items: Sequence[Any], limit: int) -> list[Any]:
    """*items* thinned to *limit* by taking every nth, the same way each time."""
    if len(items) <= limit:
        return list(items)
    step = (len(items) + limit - 1) // limit
    return list(items[::step][:limit])


def _batches(items: Sequence[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _html_is_blank(content: Any) -> bool:
    """True when *content* has no text, field, table or image a header write would put back."""
    html = content_str(content)
    if _HTML_OBJECT.search(html):
        return False
    return not _HTML_TAG.sub("", html).replace("&nbsp;", " ").replace("\xa0", " ").strip()


def _elements_hold_objects(elements: list[dict[str, Any]]) -> bool:
    for item in elements:
        if "table" in item:
            if any(_elements_hold_objects(inner) for _name, _text, _props, inner in item["cells"]):
                return True
        elif item.get("anchored"):
            return True
    return False


def _blank_region_holds_only_objects(read: dict[str, Any], snap: dict[str, Any], style: str, region: str) -> bool:
    """True when the read is empty but the header or footer still holds a watermark, frame or shape.

    Writing that empty read back takes those objects away. The write is counted as refused.
    """
    if not _html_is_blank(read.get("content")):
        return False
    if read.get("images") or read.get("fields"):
        return True
    key = f"{style}/{REGION_PROPS[region][1]}"
    return _elements_hold_objects(snap["page_regions"].get(key) or [])


def _regions_in_use(doc: Any) -> list[tuple[str, str]]:
    """``(style, region)`` for each header and footer that is on, skipping a first or left mirror."""
    styles = doc.getStyleFamilies().getByName("PageStyles")
    found: list[tuple[str, str]] = []
    for style_name in styles.getElementNames():
        style = styles.getByName(style_name)
        if not style.isInUse():
            continue
        for region, (is_on_prop, _text_prop) in REGION_PROPS.items():
            if style.getPropertyValue(is_on_prop) is not True:
                continue
            if region_mirrors_shared(style, region):
                continue
            found.append((style_name, region))
    return found


def _cells_with_text(ctx: Any, doc: Any) -> list[tuple[str, str, str]]:
    """``(table, cell, text)`` for cells that hold text, at most ``_CELLS_PER_FILE``, every nth when there are more."""
    listed = _tool(ctx, doc, "table_list")
    if listed.get("status") != "ok":
        return []
    found: list[tuple[str, str, str]] = []
    for table in listed.get("tables") or ():
        name = table["name"]
        got = _tool(ctx, doc, "table_get_cells", name=name)
        if got.get("status") != "ok":
            continue
        for cell, text in (got.get("cells") or {}).items():
            if text:
                found.append((name, cell, text))
    return _at_most(found, _CELLS_PER_FILE)


def _fix_page_numbers_in_elements(elements: list[dict[str, Any]]) -> None:
    for item in elements:
        if "table" in item:
            for _name, _text, _props, inner in item["cells"]:
                _fix_page_numbers_in_elements(inner)
            continue
        text = item["text"]
        runs: list[Any] = []
        for run in item["runs"]:
            if run[0] == "TextField" and "PageNumber" in run[1]:
                shown = run[2]
                run = (run[0], run[1], _PAGE_NUMBER_SIGN, *run[3:])
                if shown:
                    text = text.replace(str(shown), _PAGE_NUMBER_SIGN, 1)
            runs.append(run)
        item["text"] = text
        item["runs"] = runs


def _stable_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """A copy of *snap* with page numbers as a fixed sign and a missing chart subtitle as empty."""
    out = copy.deepcopy(snap)
    for elements in out["page_regions"].values():
        _fix_page_numbers_in_elements(elements)
    fields = []
    for services, shown, props in out["fields"]:
        if "PageNumber" in services:
            shown = _PAGE_NUMBER_SIGN
        fields.append((services, shown, props))
    out["fields"] = fields
    embedded = []
    for item in out["embedded"]:
        chart = item[5]
        if chart and chart.get("titles") is not None and chart["titles"].get("sub") in (None, ""):
            chart = {**chart, "titles": {**chart["titles"], "sub": ""}}
            item = (*item[:5], chart)
        embedded.append(item)
    out["embedded"] = embedded
    return out


def _header_shape_objects(doc: Any, parts: SnapshotParts) -> list[Any]:
    """Shapes the header or footer text itself lists, once each, not once per laid-out page."""
    found: list[Any] = []
    for text in parts.regions.values():
        live, _struck = region_shapes(doc, text)
        found.extend(shape for shape, _anchor in live)
    return found


def _snapshot(doc: Any) -> dict[str, Any]:
    """Document snapshot with header shapes kept only as the header lists them."""
    parts = SnapshotParts()
    snap = snapshot(doc, parts=parts)
    header_shapes = _header_shape_objects(doc, parts)
    kept = [
        entry
        for shp, _name, entry in parts.shapes
        if not any(uno_same(shp, other) for other in header_shapes)
    ]
    snap["shapes"] = rank_shape_zorders(kept)
    return snap


@contextmanager
def _opened_and_read(ctx: Any, path: Path) -> Iterator[tuple[Any, str, dict[str, Any]]]:
    """Open a copy and yield it with its ``get_content`` HTML and a snapshot, past what LibreOffice settles by itself."""
    with _opened(ctx, path) as doc:
        # With Track Changes on, the old text of a write rightly stays beside the new.
        doc.setPropertyValue("RecordChanges", False)
        # Cross-references and page numbers can be out of date until the fields and layout are refreshed.
        _refresh_fields_and_layout(doc)
        read = _tool(ctx, doc, "get_content")
        assert read.get("status") == "ok", read
        # Taken after the read, because reading a chart changes its size a little.
        yield doc, content_str(read["content"]), _snapshot(doc)


def _without_theme_links(value: Any) -> Any:
    """*value* without the links from colors to the document's theme; the colors themselves stay."""
    if isinstance(value, dict):
        out = {key: _without_theme_links(item) for key, item in value.items() if not str(key).endswith("ColorTheme")}
        if "runs" in out:
            # Words that differed only in such a link are one run now.
            merged: list[Any] = []
            for run in out["runs"]:
                if merged and run[0] == "text" and run[:2] == merged[-1][:2]:
                    merged[-1] = [*run[:2], merged[-1][2] + run[2]]
                else:
                    merged.append(run)
            out["runs"] = merged
        return out
    if isinstance(value, (list, tuple)):
        return [_without_theme_links(item) for item in value if not (isinstance(item, tuple) and item[:1] == ("CharColorTheme",))]
    return value


def _compared(snap: dict[str, Any]) -> Any:
    return _without_theme_links(visible(_stable_snapshot(snap)))


def _outcome(before: dict[str, Any], doc: Any, wrote: dict[str, Any]) -> tuple[str, str]:
    _refresh_fields_and_layout(doc)
    after = _snapshot(doc)
    seen = differences(_compared(before), _compared(after))
    if seen:
        return "VISIBLE", "; ".join(seen)[:600]
    if wrote.get("code") == "TOOL_EXECUTION_ERROR":
        return "FAILED", str(wrote.get("message"))
    if wrote.get("status") != "ok":
        return "refused", str(wrote.get("code") or wrote.get("message"))
    return ("hidden" if _stable_snapshot(after) != _stable_snapshot(before) else "same"), ""


def _undo_count(doc: Any) -> int:
    return len(doc.getUndoManager().getAllUndoActionTitles() or ())


def _undo_back(doc: Any, count: int) -> None:
    undo = doc.getUndoManager()
    while len(undo.getAllUndoActionTitles() or ()) > count and undo.isUndoPossible():
        undo.undo()


def _restored(before: dict[str, Any], doc: Any) -> tuple[bool, str]:
    _refresh_fields_and_layout(doc)
    after = _snapshot(doc)
    seen = differences(_compared(before), _compared(after))
    if seen:
        return False, "undo: " + "; ".join(seen)[:600]
    if _stable_snapshot(after) != _stable_snapshot(before):
        return False, "undo: hidden change left after undo"
    return True, ""


def _fresh_after(outcome: str) -> bool:
    return outcome in ("VISIBLE", "hidden")


def _check_paragraphs(ctx: Any, path: Path, before: dict[str, Any]) -> Iterator[tuple[str, str, str]]:
    with ExitStack() as stack:
        doc = None
        html = ""
        snap = before
        for place, text in _one_of_each_kind(before):
            if doc is None:
                doc, html, snap = stack.enter_context(_opened_and_read(ctx, path))
            span = block_span_for(html, text)
            if span is None:
                yield f"{place} {text[:40]!r}", "not found in the read", ""
                continue
            wrote = _tool(ctx, doc, "apply_content", target="search", old_content=span[2], content=span[2])
            outcome, detail = _outcome(snap, doc, wrote)
            yield f"{place} {text[:40]!r}", outcome, detail
            if _fresh_after(outcome):
                # Later paragraphs are checked on a fresh copy, so one change is reported once.
                stack.pop_all().close()
                doc = None


def _check_regions(ctx: Any, path: Path, regions: list[tuple[str, str]]) -> Iterator[tuple[str, str, str]]:
    with ExitStack() as stack:
        doc = None
        before: dict[str, Any] | None = None
        for style, region in regions:
            if doc is None:
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            assert before is not None
            label = f"{style} {region}"
            read = _tool(ctx, doc, "page_get_header_footer_text", style=style, region=region)
            if read.get("status") != "ok":
                yield label, "FAILED", str(read.get("message") or read)
                continue
            if _blank_region_holds_only_objects(read, before, style, region):
                yield label, "refused", "empty header holds a watermark or frame"
                continue
            undo_at = _undo_count(doc)
            wrote = _tool(
                ctx,
                doc,
                "page_set_header_footer_text",
                style=style,
                region=region,
                content=content_str(read.get("content")),
            )
            outcome, detail = _outcome(before, doc, wrote)
            _undo_back(doc, undo_at)
            ok, undo_detail = _restored(before, doc)
            if not ok:
                outcome, detail = "VISIBLE", undo_detail if outcome == "same" else f"{detail}; {undo_detail}"
            yield label, outcome, detail
            if _fresh_after(outcome) or not ok:
                stack.pop_all().close()
                doc = None


def _write_cell_batch(ctx: Any, doc: Any, batch: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []
    for name, cell, text in batch:
        written.append(_tool(ctx, doc, "table_set_cell", name=name, cell=cell, text=text))
    return written


def _batch_wrote(written: list[dict[str, Any]]) -> dict[str, Any]:
    for wrote in written:
        if wrote.get("status") != "ok":
            return wrote
    return {"status": "ok"}


def _check_one_cell(
    ctx: Any, doc: Any, before: dict[str, Any], name: str, cell: str, text: str
) -> tuple[str, str, bool]:
    undo_at = _undo_count(doc)
    wrote = _tool(ctx, doc, "table_set_cell", name=name, cell=cell, text=text)
    outcome, detail = _outcome(before, doc, wrote)
    _undo_back(doc, undo_at)
    restored, undo_detail = _restored(before, doc)
    if not restored:
        outcome, detail = "VISIBLE", undo_detail if outcome == "same" else f"{detail}; {undo_detail}"
    return outcome, detail, restored


def _check_cells(ctx: Any, path: Path, cells: list[tuple[str, str, str]]) -> Iterator[tuple[str, str, str]]:
    with ExitStack() as stack:
        doc = None
        before: dict[str, Any] | None = None
        for batch in _batches(cells, _CELLS_PER_COMPARE):
            if doc is None:
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            assert before is not None
            undo_at = _undo_count(doc)
            written = _write_cell_batch(ctx, doc, batch)
            outcome, detail = _outcome(before, doc, _batch_wrote(written))
            _undo_back(doc, undo_at)
            ok, undo_detail = _restored(before, doc)
            batch_changed = (
                outcome in ("VISIBLE", "hidden") or not ok or any(wrote.get("status") != "ok" for wrote in written)
            )
            if not batch_changed:
                for name, cell, _text in batch:
                    yield f"{name} {cell}", outcome, detail
                continue
            # The batch moved; undo already ran, so name the cell by writing each one alone.
            if not ok:
                yield f"{batch[0][0]} undo", "VISIBLE", undo_detail
                stack.pop_all().close()
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            for name, cell, text in batch:
                if doc is None:
                    doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
                assert before is not None
                one, one_detail, restored = _check_one_cell(ctx, doc, before, name, cell, text)
                yield f"{name} {cell}", one, one_detail
                if _fresh_after(one) or not restored:
                    stack.pop_all().close()
                    doc = None
            if doc is not None and (_fresh_after(outcome) or not ok):
                stack.pop_all().close()
                doc = None


def _check_file(ctx: Any, path: Path) -> Iterator[tuple[str, str, str]]:
    """Yield ``(what was written, outcome, detail)`` for each write-back."""

    with _opened_and_read(ctx, path) as (doc, html, before):
        yield "document", *_outcome(before, doc, _tool(ctx, doc, "apply_content", target="full_document", content=html))
        regions = _regions_in_use(doc)
        cells = _cells_with_text(ctx, doc)
    yield from _check_paragraphs(ctx, path, before)
    yield from _check_regions(ctx, path, regions)
    yield from _check_cells(ctx, path, cells)


@native_test(timeout=7200)
def test_word_files_uno(ctx: Any) -> None:
    folder = os.environ.get("WRITERAGENT_WORD_FILES")
    if not folder:
        raise unittest.SkipTest("set WRITERAGENT_WORD_FILES to a folder of .docx files")
    sources = sorted(Path(folder).glob("*.docx"))
    assert sources, f"no .docx files in {folder}"
    totals: Counter[str] = Counter()
    damaged: list[str] = []
    for source in sources:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            copied = Path(work) / "in.docx"
            shutil.copyfile(source, copied)
            for what, outcome, detail in _check_file(ctx, copied):
                line = f"{source.name} {what}: {outcome} {detail}".rstrip()
                print(line, flush=True)
                totals[outcome] += 1
                if outcome in ("VISIBLE", "FAILED"):
                    damaged.append(line)
    print(dict(totals), flush=True)
    assert not damaged, "\n".join(damaged)
