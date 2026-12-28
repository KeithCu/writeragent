# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write over a folder of real Word files, set in ``WRITERAGENT_WORD_FILES``.

For every ``.docx`` in the folder, the whole document and then one paragraph of each kind are
read with ``get_content`` and written back unchanged with ``apply_content``. Each header and
footer that is on is read with ``page_get_header_footer_text`` and written back with
``page_set_header_footer_text``. Up to 60 table cells with text are read with ``table_get_cells``
and written back with ``table_set_cell``. ``table_set_cell`` leaves a cell alone when it already
holds the text, so the cell lines check the read and that early return. A printed line per write
says ``same``, ``hidden`` (only properties no reader can see changed), ``refused`` with the tool's
code, ``FAILED`` with an error the tool did not plan for, or ``VISIBLE`` with what changed. The
test fails on those last two. The files stay out of the repository: see
docs/tests/word-files-round-trip.md.
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from com.sun.star.awt import Size
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.doc.text_helpers import (
    PARAGRAPH_SERVICE,
    is_text_table,
    is_writer_layout_copy,
    iter_elements,
    iter_portions,
)
from plugin.framework.uno_context import supports_service, uno_same
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from plugin.writer.page import REGION_PROPS, region_mirrors_shared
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
    """*items* thinned to *limit* by taking evenly spaced indexes, the same way each time."""
    if len(items) <= limit:
        return list(items)
    return [items[i * len(items) // limit] for i in range(limit)]


def _batches(items: Sequence[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _html_is_blank(content: Any) -> bool:
    """True when *content* has no text, field, table or image a header write would put back."""
    html = content_str(content)
    if _HTML_OBJECT.search(html):
        return False
    return not _HTML_TAG.sub("", html).replace("&nbsp;", " ").replace("\xa0", " ").strip()


def _blank_region_holds_only_objects(read: dict[str, Any]) -> bool:
    """True when the read is empty but the header or footer still holds a field, watermark, frame or shape.

    Writing that empty read back takes those objects away. The write is counted as refused.
    """
    if not _html_is_blank(read.get("content")):
        return False
    return bool(read.get("images") or read.get("fields"))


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


def _cells_with_text(ctx: Any, doc: Any) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """``(table, cell, text)`` for cells that hold text, at most ``_CELLS_PER_FILE``, and any failed reads."""
    listed = _tool(ctx, doc, "table_list")
    if listed.get("status") != "ok":
        return [], [("tables", "FAILED", str(listed.get("message") or listed))]
    found: list[tuple[str, str, str]] = []
    failed: list[tuple[str, str, str]] = []
    for table in listed.get("tables") or ():
        name = table["name"]
        got = _tool(ctx, doc, "table_get_cells", name=name)
        if got.get("status") != "ok":
            failed.append((f"{name} cells", "FAILED", str(got.get("message") or got)))
            continue
        for cell, text in (got.get("cells") or {}).items():
            if text:
                found.append((name, cell, text))
    return _at_most(found, _CELLS_PER_FILE), failed


def _run_shown_len(run: tuple[Any, ...]) -> int:
    """How many characters *run* contributes to the paragraph text."""
    kind = run[0]
    if kind == "text":
        return len(run[2])
    if kind == "TextField":
        return len(str(run[2] if run[2] is not None else ""))
    if kind in ("object", "Annotation"):
        return 0
    if kind == "Footnote":
        return len(str(run[1] or ""))
    if kind == "Ruby":
        return len(str(run[-1] or ""))
    if len(run) > 1 and isinstance(run[1], str):
        return len(run[1])
    return 0


def _mask_page_numbers_in_paragraph(item: dict[str, Any]) -> None:
    text = item["text"]
    runs: list[Any] = []
    offset = 0
    pieces: list[str] = []
    last = 0
    for run in item["runs"]:
        shown_len = _run_shown_len(run)
        if run[0] == "TextField" and "PageNumber" in run[1]:
            shown = str(run[2] if run[2] is not None else "")
            pieces.append(text[last:offset])
            pieces.append(_PAGE_NUMBER_SIGN)
            last = offset + len(shown)
            run = (run[0], run[1], _PAGE_NUMBER_SIGN, *run[3:])
        runs.append(run)
        offset += shown_len
    pieces.append(text[last:])
    item["text"] = "".join(pieces)
    item["runs"] = runs


def _frame_names_in(elements: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for item in elements:
        if "table" in item:
            for _name, _text, _props, inner in item["cells"]:
                names.update(_frame_names_in(inner))
            continue
        for run in item["runs"]:
            if run[0] == "object" and run[1] == "frame":
                names.add(run[2])
        for obj in item["anchored"]:
            if obj[0] == "frame":
                names.add(obj[1])
    return names


def _fix_page_numbers_in_elements(elements: list[dict[str, Any]]) -> None:
    for item in elements:
        if "table" in item:
            # The cell's own text is cell.getString(); the paragraphs hold the same words and
            # are the ones compared, so a laid-out page number in the raw cell text is dropped.
            masked_cells = []
            for name, _text, props, inner in item["cells"]:
                _fix_page_numbers_in_elements(inner)
                masked_cells.append((name, "", props, inner))
            item["cells"] = masked_cells
            continue
        _mask_page_numbers_in_paragraph(item)


def _frame_plain_text(elements: list[dict[str, Any]]) -> str:
    """Text of a frame as ``_frame_text`` records it: empty when the frame holds only a table."""
    first = next(iter(elements), None)
    if first is not None and "table" in first:
        return ""
    return "\n".join(item["text"] for item in elements if "text" in item)


def _mask_frame_entries(elements: list[dict[str, Any]], texts: dict[str, str]) -> None:
    for item in elements:
        if "table" in item:
            for _name, _text, _props, inner in item["cells"]:
                _mask_frame_entries(inner, texts)
            continue
        runs = []
        for run in item["runs"]:
            if run[0] == "object" and run[1] == "frame" and run[2] in texts:
                run = (*run[:-1], texts[run[2]])
            runs.append(run)
        item["runs"] = runs
        anchored = []
        for obj in item["anchored"]:
            if obj[0] == "frame" and obj[1] in texts:
                obj = (*obj[:-1], texts[obj[1]])
            anchored.append(obj)
        item["anchored"] = anchored


def _stable_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """A copy of *snap* with page numbers as a fixed sign and a missing chart subtitle as empty."""
    out = copy.deepcopy(snap)
    frame_names: set[str] = set()
    for elements in out["page_regions"].values():
        frame_names.update(_frame_names_in(elements))
        _fix_page_numbers_in_elements(elements)
    frames = []
    frame_texts: dict[str, str] = {}
    for name, anchor, props, els in out["frames"]:
        if name in frame_names:
            _fix_page_numbers_in_elements(els)
            frame_texts[name] = _frame_plain_text(els)
        frames.append((name, anchor, props, els))
    out["frames"] = frames
    for elements in out["page_regions"].values():
        _mask_frame_entries(elements, frame_texts)
    for _name, _anchor, _props, els in out["frames"]:
        if _name in frame_names:
            _mask_frame_entries(els, frame_texts)
    fields = []
    for services, shown, props in out["fields"]:
        if "PageNumber" in services:
            shown = _PAGE_NUMBER_SIGN
        fields.append((services, shown, props))
    out["fields"] = sorted(fields, key=repr)
    embedded = []
    for item in out["embedded"]:
        chart = item[5]
        if chart and chart.get("titles") is not None and chart["titles"].get("sub") in (None, ""):
            chart = {**chart, "titles": {**chart["titles"], "sub": ""}}
            item = (*item[:5], chart)
        embedded.append(item)
    out["embedded"] = embedded
    return out


def _nested_texts(text_obj: Any) -> list[Any]:
    found = [text_obj]
    for item in iter_elements(text_obj.createEnumeration()):
        if is_text_table(item):
            for cell_name in item.getCellNames():
                found.extend(_nested_texts(item.getCellByName(cell_name)))
    return found


def _shape_hangs_in(shp: Any, texts: list[Any]) -> bool:
    anchor = shp.getAnchor()
    if anchor is None:
        return False
    anchor_text = anchor.getText()
    if anchor_text is None:
        return False
    return any(uno_same(anchor_text, text) for text in texts)


def _mask_paragraph_page_numbers(para: Any) -> tuple[str, bool]:
    text = para.getString()
    offset = 0
    pieces: list[str] = []
    last = 0
    found = False
    for portion, kind in iter_portions(para.createEnumeration()):
        if kind == "SoftPageBreak":
            continue
        shown = portion.getString()
        if kind == "TextField":
            field = portion.getPropertyValue("TextField")
            services = tuple(
                s.rsplit(".", 1)[-1]
                for s in field.getSupportedServiceNames()
                if "textfield" in s.lower() and not s.endswith(".TextField")
            )
            if "PageNumber" in services:
                found = True
                pieces.append(text[last:offset])
                pieces.append(_PAGE_NUMBER_SIGN)
                last = offset + len(shown)
        offset += len(shown)
    pieces.append(text[last:])
    return "".join(pieces), found


def _mask_xtext_page_numbers(text_obj: Any) -> tuple[str, bool]:
    parts: list[str] = []
    found = False
    for item in iter_elements(text_obj.createEnumeration()):
        if is_text_table(item):
            for cell_name in item.getCellNames():
                cell_text, hit = _mask_xtext_page_numbers(item.getCellByName(cell_name))
                parts.append(cell_text)
                found = found or hit
            continue
        if supports_service(item, PARAGRAPH_SERVICE):
            para_text, hit = _mask_paragraph_page_numbers(item)
            parts.append(para_text)
            found = found or hit
    return "\n".join(parts), found


def _snapshot(doc: Any) -> dict[str, Any]:
    """Document snapshot with each header shape kept once, not once per laid-out page."""
    parts = SnapshotParts()
    snap = snapshot(doc, parts=parts)
    # Writer lists a header or footer shape once per laid-out page
    # (SwDrawVirtObj::AddToDrawingPage, sw/source/core/draw/dcontact.cxx).
    # is_writer_layout_copy drops those copies, including shapes that sit in a header table.
    masters: list[tuple[Any, list[Any]]] = []
    region_texts: list[Any] = []
    for text in parts.regions.values():
        region_texts.extend(_nested_texts(text))
    kept: list[dict[str, Any]] = []
    for shp, _name, entry in parts.shapes:
        if is_writer_layout_copy(shp, masters):
            continue
        if entry.get("text") and _shape_hangs_in(shp, region_texts) and supports_service(shp, "com.sun.star.drawing.Text"):
            masked, found = _mask_xtext_page_numbers(shp)
            if found:
                entry = {**entry, "text": masked}
        kept.append(entry)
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
        hidden = differences(_stable_snapshot(before), _stable_snapshot(after))
        return False, "undo: hidden change left after undo: " + "; ".join(hidden)[:600]
    return True, ""


def _write_then_undo(
    doc: Any, before: dict[str, Any], write: Callable[[], dict[str, Any]]
) -> tuple[str, str, bool]:
    """Write, judge the document, undo, and say whether the document came back."""
    undo_at = _undo_count(doc)
    wrote = write()
    outcome, detail = _outcome(before, doc, wrote)
    _undo_back(doc, undo_at)
    restored, undo_detail = _restored(before, doc)
    if not restored:
        outcome = "VISIBLE"
        detail = "; ".join(part for part in (detail, undo_detail) if part)
    return outcome, detail, restored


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
            if _blank_region_holds_only_objects(read):
                yield label, "refused", "empty header holds a field, watermark, frame or shape"
                continue
            content = content_str(read.get("content"))
            outcome, detail, restored = _write_then_undo(
                doc,
                before,
                lambda style=style, region=region, content=content: _tool(
                    ctx,
                    doc,
                    "page_set_header_footer_text",
                    style=style,
                    region=region,
                    content=content,
                ),
            )
            yield label, outcome, detail
            if _fresh_after(outcome) or not restored:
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


def _check_cells(ctx: Any, path: Path, cells: list[tuple[str, str, str]]) -> Iterator[tuple[str, str, str]]:
    with ExitStack() as stack:
        doc = None
        before: dict[str, Any] | None = None
        for batch in _batches(cells, _CELLS_PER_COMPARE):
            if doc is None:
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            assert before is not None
            written: list[dict[str, Any]] = []

            def write_batch(
                batch: list[tuple[str, str, str]] = batch,
                written: list[dict[str, Any]] = written,
            ) -> dict[str, Any]:
                written.extend(_write_cell_batch(ctx, doc, batch))
                return _batch_wrote(written)

            outcome, detail, restored = _write_then_undo(doc, before, write_batch)
            batch_changed = (
                outcome in ("VISIBLE", "hidden") or not restored or any(wrote.get("status") != "ok" for wrote in written)
            )
            if not batch_changed:
                for name, cell, _text in batch:
                    yield f"{name} {cell}", outcome, detail
                continue
            # The batch moved; undo already ran, so name the cell by writing each one alone.
            if not restored:
                stack.pop_all().close()
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            single_changed = False
            for name, cell, text in batch:
                if doc is None:
                    doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
                assert before is not None
                one, one_detail, one_restored = _write_then_undo(
                    doc,
                    before,
                    lambda name=name, cell=cell, text=text: _tool(
                        ctx, doc, "table_set_cell", name=name, cell=cell, text=text
                    ),
                )
                yield f"{name} {cell}", one, one_detail
                if _fresh_after(one) or not one_restored:
                    single_changed = True
                    stack.pop_all().close()
                    doc = None
            if outcome in ("VISIBLE", "hidden") and not single_changed:
                first, last = batch[0], batch[-1]
                yield f"{first[0]} {first[1]} to {last[0]} {last[1]}", outcome, detail
            if doc is not None and (_fresh_after(outcome) or not restored):
                stack.pop_all().close()
                doc = None


def _check_file(ctx: Any, path: Path) -> Iterator[tuple[str, str, str]]:
    """Yield ``(what was written, outcome, detail)`` for each write-back."""

    with _opened_and_read(ctx, path) as (doc, html, before):
        regions = _regions_in_use(doc)
        cells, failed_reads = _cells_with_text(ctx, doc)
        yield "document", *_outcome(before, doc, _tool(ctx, doc, "apply_content", target="full_document", content=html))
    yield from failed_reads
    yield from _check_paragraphs(ctx, path, before)
    yield from _check_regions(ctx, path, regions)
    yield from _check_cells(ctx, path, cells)


def _add_page(doc: Any) -> None:
    body = doc.getText()
    body.insertControlCharacter(body.getEnd(), PARAGRAPH_BREAK, False)
    body.getEnd().setPropertyValue("BreakType", PAGE_BEFORE)


def _header_with_shape(doc: Any) -> Any:
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Letterhead")
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setSize(Size(3000, 700))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    header.insertTextContent(header.getStart(), shape, False)
    return shape


@native_test
def test_header_shape_counts_once_uno(ctx: Any) -> None:
    """A header shape is counted once across pages, and a resize on one page is reported."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        _header_with_shape(doc)
        for _page in range(3):
            _add_page(doc)
        _refresh_fields_and_layout(doc)
        before = _snapshot(doc)
        assert len(before["shapes"]) == 1
        _add_page(doc)
        _refresh_fields_and_layout(doc)
        assert _snapshot(doc)["shapes"] == before["shapes"]

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        shape = _header_with_shape(doc)
        _refresh_fields_and_layout(doc)
        before = _snapshot(doc)
        shape.setSize(Size(9000, 2000))
        outcome, _detail = _outcome(before, doc, {"status": "ok"})
        assert outcome == "VISIBLE"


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
