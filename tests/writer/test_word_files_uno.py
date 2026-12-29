# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write over a folder of real Word files, set in ``WRITERAGENT_WORD_FILES``.

For every ``.docx`` in the folder, the whole document and then one paragraph of each kind are
read with ``get_content`` and written back unchanged with ``apply_content``. Each header and
footer that is on is read with ``page_get_header_footer_text`` and written back with
``page_set_header_footer_text``. Up to 60 table cells with text are read with ``table_get_cells``.
Each cell is written with ``table_set_cell`` as its text plus one letter, then as the original
text; the document is compared, and both writes are undone. A printed line per write
says ``same``, ``hidden`` (only properties no reader can see changed), ``refused`` with the tool's
code, ``FAILED`` with an error the tool did not plan for, ``known`` with a recorded difference, or
``VISIBLE`` with what changed. The test fails on ``VISIBLE`` and ``FAILED``. The files stay out of the
repository: see docs/tests/word-files-round-trip.md.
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
from tests.writer.doc_builders import body_elements, body_texts, load_word_docx, word_run
from tests.writer.roundtrip import (
    SnapshotParts,
    _field_services,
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
_CELL_EXTRA_LETTER = "x"
# Adding a letter to a cell whose last run is one character writes that character at the
# paragraph end, where it takes Word's paragraph-mark look (w:pPr/w:rPr). Writing the
# original back leaves that look. The compare still runs; a match after dropping that
# last character from both snapshots is reported as known and does not fail the suite.
_KNOWN_CELL_LAST_CHAR = "the last run was one character and only that character's look changed"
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


def _mask_page_numbers_in_paragraph(item: dict[str, Any]) -> None:
    """Put the page-number sign in each PageNumber run. The paragraph text is already masked."""
    runs: list[Any] = []
    for run in item["runs"]:
        if run[0] == "TextField" and "PageNumber" in run[1]:
            run = (run[0], run[1], _PAGE_NUMBER_SIGN, *run[3:])
        runs.append(run)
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
    for name, _anchor, _props, els in out["frames"]:
        if name in frame_names:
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
            if "PageNumber" in _field_services(field):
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


def _store_masked_region_text(text: Any, elements: list[dict[str, Any]]) -> None:
    """Write each live paragraph's text, with page numbers as ``#``, into the snapshot.

    The snapshot records a content control as one run with empty text, so offsets counted
    from those runs miss the words inside the control. ``iter_portions`` looks inside
    content controls, so the live paragraph owns the masked text. ``body_elements`` is the
    same walk the snapshot uses, so the order matches.
    """
    for item, live in zip(elements, body_elements(text)):
        if "table" in item:
            for cell in item["cells"]:
                _store_masked_region_text(live.getCellByName(cell[0]), cell[3])
        else:
            item["text"], _found = _mask_paragraph_page_numbers(live)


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
        if entry.get("text") and _shape_hangs_in(shp, region_texts):
            # A text box keeps its words in a hidden frame and forwards only XText
            # (SwTextBoxHelper::queryInterface, sw/source/core/doc/textboxhelper.cxx),
            # so the shape itself cannot be enumerated.
            masked, found = _mask_xtext_page_numbers(shp.getText())
            if found:
                entry = {**entry, "text": masked}
        kept.append(entry)
    snap["shapes"] = rank_shape_zorders(kept)
    for key, text in parts.regions.items():
        _store_masked_region_text(text, snap["page_regions"][key])
    frame_names: set[str] = set()
    for elements in snap["page_regions"].values():
        frame_names.update(_frame_names_in(elements))
    frame_coll = doc.getTextFrames()
    for name, _anchor, _props, els in snap["frames"]:
        if name in frame_names:
            _store_masked_region_text(frame_coll.getByName(name).getText(), els)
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


def _drop_last_char_of_compared_run(para: dict[str, Any]) -> None:
    """Drop the last character of *para*'s last compared text run, or the run if it was one character."""
    runs = para["runs"]
    if not runs or runs[-1][0] != "text":
        return
    *rest, last = runs
    short = last[2][:-1]
    para["runs"] = [*rest, [*last[:2], short]] if short else rest


def _drop_last_one_char_runs_in_cell(before_raw: list[dict[str, Any]], *snaps: list[Any]) -> bool:
    """Drop last characters in compared paragraphs of one cell whose last raw text run is one character.

    Nested tables recurse. Returns False when a compared tree no longer lines up, so the
    original differences stay ``VISIBLE``.
    """
    if any(len(snap) != len(before_raw) for snap in snaps):
        return False
    aligned = True
    for idx, item in enumerate(before_raw):
        compared_items = [snap[idx] for snap in snaps]
        if "table" in item:
            if not _drop_last_one_char_runs_in_table(item, *compared_items):
                aligned = False
            continue
        raw_text = [run[2] for run in item["runs"] if run[0] == "text" and run[2]]
        if raw_text and len(raw_text[-1]) == 1:
            for other in compared_items:
                if "runs" not in other:
                    return False
                _drop_last_char_of_compared_run(other)
    return aligned


def _drop_last_one_char_runs_in_table(before_table: dict[str, Any], *compared_tables: Any) -> bool:
    """Walk a raw table and the matching compared tables, dropping last characters inside cells.

    Compared tables have no ``table`` key, so the raw table owns the walk.
    """
    if any("cells" not in other or len(other["cells"]) != len(before_table["cells"]) for other in compared_tables):
        return False
    aligned = True
    for cell_idx, cell in enumerate(before_table["cells"]):
        inners = [other["cells"][cell_idx][2] for other in compared_tables]
        if not _drop_last_one_char_runs_in_cell(cell[3], *inners):
            aligned = False
    return aligned


def _drop_last_one_char_cell_runs(before_body: list[dict[str, Any]], *compared_bodies: list[Any]) -> bool:
    """Drop last characters only in table cells; body paragraphs keep their last character."""
    if any(len(body) != len(before_body) for body in compared_bodies):
        return False
    aligned = True
    for idx, item in enumerate(before_body):
        if "table" not in item:
            continue
        if not _drop_last_one_char_runs_in_table(item, *[body[idx] for body in compared_bodies]):
            aligned = False
    return aligned


def _only_cell_last_char_look_changed(
    before: dict[str, Any], compared_before: Any, compared_after: Any
) -> bool:
    """True when nothing differs after dropping each one-character last cell run from both compared snapshots."""
    left = copy.deepcopy(compared_before)
    right = copy.deepcopy(compared_after)
    if not _drop_last_one_char_cell_runs(before["body"], left["body"], right["body"]):
        return False
    return not differences(left, right)


def _printed_differences(seen: list[str], wrote: dict[str, Any]) -> str:
    """Join *seen* for the printed line, and keep a refusal or error code when the write was not ok."""
    detail = "; ".join(seen)[:600]
    if wrote.get("status") != "ok":
        code = wrote.get("code") or wrote.get("message")
        if code:
            detail = "; ".join(part for part in (detail, str(code)) if part)
    return detail


def _outcome(
    before: dict[str, Any], doc: Any, wrote: dict[str, Any], *, cell_write: bool = False
) -> tuple[str, str]:
    _refresh_fields_and_layout(doc)
    after = _snapshot(doc)
    compared_before = _compared(before)
    compared_after = _compared(after)
    seen = differences(compared_before, compared_after)
    if seen:
        # Classify on the full snapshots; only the printed line is shortened.
        if cell_write and _only_cell_last_char_look_changed(before, compared_before, compared_after):
            return "known", "; ".join((_KNOWN_CELL_LAST_CHAR, "; ".join(seen)[:600]))
        return "VISIBLE", _printed_differences(seen, wrote)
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
    doc: Any, before: dict[str, Any], write: Callable[[], dict[str, Any]], *, cell_write: bool = False
) -> tuple[str, str, bool]:
    """Write, judge the document, undo, and say whether the document came back."""
    undo_at = _undo_count(doc)
    wrote = write()
    outcome, detail = _outcome(before, doc, wrote, cell_write=cell_write)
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
            outcome, detail, _restored = _write_then_undo(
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
            if _fresh_after(outcome):
                stack.pop_all().close()
                doc = None


def _write_cell_for_real(ctx: Any, doc: Any, name: str, cell: str, text: str) -> list[dict[str, Any]]:
    """Write *text* plus one letter, then *text*, so ``table_set_cell`` cannot skip the cell."""
    return [
        _tool(ctx, doc, "table_set_cell", name=name, cell=cell, text=text + _CELL_EXTRA_LETTER),
        _tool(ctx, doc, "table_set_cell", name=name, cell=cell, text=text),
    ]


def _write_cell_batch(ctx: Any, doc: Any, batch: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []
    for name, cell, text in batch:
        written.extend(_write_cell_for_real(ctx, doc, name, cell, text))
    return written


def _batch_wrote(written: list[dict[str, Any]]) -> dict[str, Any]:
    """The one result that stands for the batch: an unplanned error first, then a refusal."""
    bad = [wrote for wrote in written if wrote.get("status") != "ok"]
    unplanned = [wrote for wrote in bad if wrote.get("code") == "TOOL_EXECUTION_ERROR"]
    return next(iter(unplanned or bad), {"status": "ok"})


def _check_cells(ctx: Any, path: Path, cells: list[tuple[str, str, str]]) -> Iterator[tuple[str, str, str]]:
    with ExitStack() as stack:
        doc = None
        before: dict[str, Any] | None = None
        for batch in _batches(cells, _CELLS_PER_COMPARE):
            if doc is None:
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            assert before is not None
            outcome, detail, restored = _write_then_undo(
                doc,
                before,
                lambda batch=batch: _batch_wrote(_write_cell_batch(ctx, doc, batch)),
                cell_write=True,
            )
            if outcome == "same":
                for name, cell, _text in batch:
                    yield f"{name} {cell}", outcome, detail
                continue
            # The batch was not `same`; undo already ran, so name the cell by writing each one alone.
            if not restored:
                stack.pop_all().close()
                doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
            alone: set[str] = set()
            for name, cell, text in batch:
                if doc is None:
                    doc, _html, before = stack.enter_context(_opened_and_read(ctx, path))
                assert before is not None
                one, one_detail, _one_restored = _write_then_undo(
                    doc,
                    before,
                    lambda name=name, cell=cell, text=text: _batch_wrote(
                        _write_cell_for_real(ctx, doc, name, cell, text)
                    ),
                    cell_write=True,
                )
                yield f"{name} {cell}", one, one_detail
                alone.add(one)
                if _fresh_after(one):
                    stack.pop_all().close()
                    doc = None
            # No cell alone gave the batch's result, so report it for the batch.
            if outcome not in alone:
                first, last = batch[0], batch[-1]
                yield f"{first[0]} {first[1]} to {last[0]} {last[1]}", outcome, detail
            if doc is not None and _fresh_after(outcome):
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


def _insert_page_number(doc: Any, text: Any) -> None:
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    text.insertTextContent(text.getEnd(), field, False)


def _wrap_paragraph_content_control(doc: Any, para: Any, length: int | None = None) -> None:
    """Wrap the start of *para*, or the whole paragraph when *length* is omitted."""
    text = para.getText()
    cur = text.createTextCursorByRange(para.getStart())
    if length is None:
        cur.gotoRange(para.getEnd(), True)
    else:
        cur.goRight(length, True)
    text.insertTextContent(cur, doc.createInstance("com.sun.star.text.ContentControl"), True)


def _header_page_number_cases(doc: Any) -> None:
    """A header with Version 1, a content control, a wrapped page number, and a text box."""
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Version 1 - Page ")
    _insert_page_number(doc, header)

    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    header.insertString(header.getEnd(), "Master Agreement - Page ", False)
    _insert_page_number(doc, header)
    _wrap_paragraph_content_control(doc, body_elements(header)[1], len("Master Agreement"))

    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    header.insertString(header.getEnd(), "Page ", False)
    _insert_page_number(doc, header)
    _wrap_paragraph_content_control(doc, body_elements(header)[2])

    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(4000, 1200))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    header.insertTextContent(header.getStart(), shape, False)
    shape.setPropertyValue("TextBox", True)
    # Autogrow follows the live page-number digits, so the box size would change
    # when a later page is laid out even after the snapshot text is masked.
    shape.setPropertyValue("TextAutoGrowHeight", False)
    box = shape.getText()
    box.setString("Page ")
    _insert_page_number(doc, box)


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


@native_test
def test_header_page_number_is_masked_uno(ctx: Any) -> None:
    """A later page does not change masked header page numbers in text, controls, frames or boxes."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        _header_page_number_cases(doc)
        _refresh_fields_and_layout(doc)
        before = _snapshot(doc)
        header_paras = before["page_regions"]["Standard/HeaderText"]
        assert header_paras[0]["text"] == "Version 1 - Page #"
        compared_before = _compared(before)
        _add_page(doc)
        _refresh_fields_and_layout(doc)
        compared_after = _compared(_snapshot(doc))
        assert compared_after["shapes"] == compared_before["shapes"]
        assert compared_after["frames"] == compared_before["frames"]
        assert compared_after["page_regions"] == compared_before["page_regions"]


@native_test
def test_table_cell_letter_then_original_uno(ctx: Any) -> None:
    """Writing a letter and then the original leaves plain, line-break and two-paragraph cells; a one-character last run that takes the paragraph mark's look is known."""
    mark = "<w:pPr><w:rPr><w:b/></w:rPr></w:pPr>"
    wdoc = load_word_docx(
        ctx,
        [[
            word_run("Hello"),
            word_run("Cover") + "<w:r><w:br/></w:r>" + word_run("Page"),
            word_run("one") + "</w:p><w:p>" + word_run("two"),
            mark + word_run("Filled", "<w:b/>") + word_run("4"),
            mark + word_run("A"),
            word_run("Filled", "<w:b/>") + word_run("4"),
        ]],
    )
    try:
        wdoc.setPropertyValue("RecordChanges", False)
        table = wdoc.getTextTables().getByIndex(0)
        name = table.getName()
        listed = _tool(ctx, wdoc, "table_get_cells", name=name)
        assert listed.get("status") == "ok", listed
        before = _snapshot(wdoc)
        expect = {
            "A1": ("same", ["Hello"]),
            "B1": ("same", ["Cover\nPage"]),
            "C1": ("same", ["one", "two"]),
            "D1": ("known", ["Filled4"]),
            "E1": ("known", ["A"]),
            "F1": ("same", ["Filled4"]),
        }
        for cell_name, text in listed["cells"].items():
            cell = table.getCellByName(cell_name)
            undo_at = _undo_count(wdoc)
            plus = _tool(ctx, wdoc, "table_set_cell", name=name, cell=cell_name, text=text + _CELL_EXTRA_LETTER)
            assert plus.get("status") == "ok", plus
            # The extra letter has to land; otherwise the original write is the old early return.
            assert cell.getString().endswith(_CELL_EXTRA_LETTER), cell.getString()
            orig = _tool(ctx, wdoc, "table_set_cell", name=name, cell=cell_name, text=text)
            outcome, detail = _outcome(before, wdoc, orig, cell_write=True)
            want, paras = expect[cell_name]
            assert outcome == want, (cell_name, outcome, detail)
            assert body_texts(cell) == paras, (cell_name, body_texts(cell))
            _undo_back(wdoc, undo_at)
            restored, undo_detail = _restored(before, wdoc)
            assert restored, undo_detail
            before = _snapshot(wdoc)
    finally:
        TestingFactory.close_doc(wdoc)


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
