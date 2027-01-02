# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""PaddleOCR / PP-Structure backend for trusted vision helpers."""
from __future__ import annotations

import importlib
import io
import logging
from collections.abc import Iterator
from html.parser import HTMLParser
from typing import Any, cast

from plugin.scripting.venv.results import exc_message
from plugin.vision.venv.vision_html_export import (
    block_to_html,
    blocks_from_vision_result,
    finalize_fragment,
    tables_to_html,
)
from plugin.vision.vision_common import (
    MAX_TABLE_ROWS,
    bbox_to_xywh,
    css_inline_unavailable_result,
    error_result,
    is_css_inline_import_error,
    ok_result,
    root_exception_message,
    table_from_span_cells,
    table_to_tsv_lines,
)

log = logging.getLogger(__name__)

_paddle_ocr_engine: Any = None
_paddle_ocr_lang: str | None = None
_pp_structure_engine: Any = None
_pp_structure_lang: str | None = None

# BCP-47 tags whose PP-OCR code (paddleocr/_utils/langs.py, _pipelines/ocr.py _get_ocr_model_names) is not the
# primary subtag. Keys are lowercase; a tag is matched on its longest listed prefix (zh-hant-tw -> zh-hant).
# None marks a BCP-47 language whose primary subtag is a PP-OCR code for a different language: PP-OCR "ka"
# is Kannada (reached through "kn"), so Georgian ("ka", "ka-GE", "ka-Geor") has no Paddle model.
_PADDLE_LANG_ALIASES: dict[str, str | None] = {
    "zh": "ch",
    "zh-hans": "ch",
    "zh-cn": "ch",
    "zh-sg": "ch",
    "zh-hant": "chinese_cht",
    "zh-tw": "chinese_cht",
    "zh-hk": "chinese_cht",
    "zh-mo": "chinese_cht",
    "ja": "japan",
    "ko": "korean",
    "nb": "no",
    "nn": "no",
    "sr": "rs_cyrillic",
    "sr-cyrl": "rs_cyrillic",
    "sr-latn": "rs_latin",
    "fil": "tl",
    "ce": "che",
    "av": "ava",
    "kn": "ka",
    "ka": None,
}
# PaddleOCR 3.x PaddleOCR.__init__ and PPStructureV3.__init__ raise ValueError with this prefix when no model
# serves the requested lang (paddleocr/_pipelines/ocr.py, pp_structurev3.py; same text in 3.0 and 3.7).
_PADDLE_NO_MODEL_PREFIX = "No models are available for"


def paddle_lang_code(raw: Any) -> str | None:
    """PP-OCR ``lang`` code for the inferred OCR language, or None when Paddle has no model for it.

    Uses the first non-empty comma entry, drops an ``iso:`` prefix, and ignores case. Empty means ``en``.
    Only ``-`` separates BCP-47 subtags, because PP-OCR's own codes contain ``_`` (rs_latin, chinese_cht).
    Listed aliases win; otherwise the region and other subtags are dropped (en-US -> en), so PP-OCR codes
    pass through unchanged.
    """
    entry = next((part.strip() for part in str(raw or "").split(",") if part.strip()), "")
    tag = entry.lower().removeprefix("iso:").strip()
    if not tag:
        return "en"
    subtags = tag.split("-")
    for count in range(len(subtags), 0, -1):
        prefix = "-".join(subtags[:count])
        if prefix in _PADDLE_LANG_ALIASES:
            return _PADDLE_LANG_ALIASES[prefix]
    return subtags[0]


def _language_unsupported(requested: str, helper: str) -> dict[str, Any]:
    return error_result(
        "OCR_LANGUAGE_UNSUPPORTED",
        f"PaddleOCR has no model for the OCR language {requested!r}. Choose a Docling OCR engine in Settings, or check the document text language near the image.",
        helper=helper,
        details={"language": requested, "engine": "paddle"},
    )


def _get_paddle_ocr(lang: str) -> Any:
    """Lazy-init one PaddleOCR instance per worker process (module singleton)."""
    global _paddle_ocr_engine, _paddle_ocr_lang
    if _paddle_ocr_engine is not None and _paddle_ocr_lang == lang:
        return _paddle_ocr_engine
    # Guard (ImportError, AttributeError): paddleocr may not export PaddleOCR.
    # Callers catch constructor exceptions so they do not escape unhandled.
    try:
        paddleocr_mod = importlib.import_module("paddleocr")
        paddle_ocr_cls = paddleocr_mod.PaddleOCR
    except (ImportError, AttributeError) as exc:
        raise ImportError("paddleocr is not installed") from exc
    # show_log is a 2.x-only kwarg. 3.x does not list it in
    # _DEPRECATED_PARAM_NAME_MAPPING, so PaddleX raises
    # ValueError: Unknown argument: show_log (or TypeError on a strict
    # signature) and the engine never starts. 2.x defaults show_log off, so
    # omitting it still constructs. use_angle_cls is the 2.x flag and the 3.x
    # alias of use_textline_orientation.
    _paddle_ocr_engine = paddle_ocr_cls(use_angle_cls=True, lang=lang)
    _paddle_ocr_lang = lang
    return _paddle_ocr_engine


def _run_paddle_ocr(engine: Any, image_array: Any) -> Any:
    """Call 3.x ``predict`` or 2.x ``ocr(..., cls=True)``.

    3.x still has ``ocr``, but that method only forwards ``**kwargs`` to
    ``predict``. ``predict`` is keyword-only and has no ``cls``, so
    ``ocr(image, cls=True)`` raises TypeError and the Result parser never
    runs. 2.x defines ``ocr`` only; ``cls=True`` runs the angle classifier
    loaded with ``use_angle_cls``.
    """
    if hasattr(engine, "predict"):
        return engine.predict(image_array)
    if hasattr(engine, "ocr"):
        return engine.ocr(image_array, cls=True)
    raise RuntimeError("PaddleOCR engine has no ocr or predict method")


def _iter_pages(raw: Any) -> list[Any]:
    """List of pages from a list, tuple, or PaddleX generator. ``None`` pages dropped."""
    if isinstance(raw, Iterator):
        raw = list(raw)
    if raw is None:
        return []
    if isinstance(raw, tuple):
        raw = list(raw)
    if isinstance(raw, list):
        return [page for page in raw if page is not None]
    return [raw]


def _dict_views(obj: Any) -> list[dict[str, Any]]:
    """``Result.json`` when it is a dict, then *obj* when *obj* is a dict."""
    views: list[dict[str, Any]] = []
    try:
        view = getattr(obj, "json", None)
    except Exception:
        # A broken Result.json must not hide the dict body (2.x regions, or the
        # live Result keys). Unexpected: the property is part of the PaddleX contract.
        log.exception("Paddle Result.json failed")
        view = None
    if isinstance(view, dict):
        views.append(view)
    if isinstance(obj, dict):
        views.append(obj)
    return views


def _looks_like_v3_payload(data: dict[str, Any]) -> bool:
    return "rec_texts" in data or "parsing_res_list" in data or "table_res_list" in data


def _paddle_payload(obj: Any) -> dict[str, Any] | None:
    """3.x OCR or PP-Structure page, or None for a 2.x line list / region.

    PaddleOCR 3.x ``ocr`` / ``predict`` returns a Result. ``Result.json`` and the
    printed form are ``{"res": payload}`` (``rec_texts`` / ``rec_scores`` /
    ``rec_polys``, or ``parsing_res_list`` + ``table_res_list``). The object is
    also a dict, but PP-Structure stores LayoutBlock instances there and the
    ``block_label`` schema only on ``.json``. 2.x regions use ``res`` for line
    text or ``{"html": ...}`` — those must not be unwrapped as a page.
    """
    for data in _dict_views(obj):
        inner = data.get("res")
        if isinstance(inner, dict) and _looks_like_v3_payload(inner):
            return inner
        if _looks_like_v3_payload(data):
            return data
    return None


def _seq(value: Any) -> Any:
    """None → empty. Leave numpy arrays alone; ``array or []`` raises on them."""
    return () if value is None else value


def _seq_item(seq: Any, index: int) -> Any:
    if seq is None:
        return None
    try:
        if index >= len(seq):
            return None
    except TypeError:
        return None
    return seq[index]


def _parse_ocr_v3(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """``rec_texts`` / ``rec_scores`` / ``rec_polys`` (``rec_boxes`` if no polys)."""
    regions: list[dict[str, Any]] = []
    texts: list[str] = []
    rec_texts = _seq(payload.get("rec_texts"))
    rec_scores = _seq(payload.get("rec_scores"))
    boxes = payload.get("rec_polys")
    if boxes is None:
        boxes = payload.get("rec_boxes")
    for index, text_raw in enumerate(rec_texts):
        text = str(text_raw or "").strip()
        if not text:
            continue
        score_raw = _seq_item(rec_scores, index)
        try:
            confidence = float(score_raw) if score_raw is not None else 0.0
        except (TypeError, ValueError):
            confidence = 0.0
        box_raw = _seq_item(boxes, index)
        regions.append(
            {
                "box": bbox_to_xywh(box_raw) if box_raw is not None else [0, 0, 0, 0],
                "text": text,
                "confidence": confidence,
            }
        )
        texts.append(text)
    return regions, texts


def _parse_ocr_v2_lines(raw_lines: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    regions: list[dict[str, Any]] = []
    texts: list[str] = []
    for line in raw_lines:
        if not line or not isinstance(line, (list, tuple)) or len(line) < 2:
            continue
        box_raw, text_info = line[0], line[1]
        if isinstance(text_info, (list, tuple)) and text_info:
            text = str(text_info[0] or "").strip()
            # Non-numeric 2.x confidence falls back to 0.0 instead of aborting extract_text.
            try:
                confidence = float(text_info[1]) if len(text_info) > 1 else 0.0
            except (TypeError, ValueError):
                confidence = 0.0
        elif isinstance(text_info, str):
            text = text_info.strip()
            confidence = 0.0
        else:
            continue
        if not text:
            continue
        regions.append(
            {
                "box": bbox_to_xywh(box_raw),
                "text": text,
                "confidence": confidence,
            }
        )
        texts.append(text)
    return regions, texts


def _parse_ocr_lines(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """2.x ``[[box, (text, score)], ...]`` pages and 3.x Result pages.

    Paddle 3.x pages are Result objects—_iter_pages must accept non-list payloads or text is empty.
    """
    regions: list[dict[str, Any]] = []
    texts: list[str] = []
    for page in _iter_pages(raw):
        payload = _paddle_payload(page)
        if isinstance(payload, dict) and "rec_texts" in payload:
            page_regions, page_texts = _parse_ocr_v3(payload)
        elif isinstance(page, list):
            page_regions, page_texts = _parse_ocr_v2_lines(page)
        else:
            continue
        regions.extend(page_regions)
        texts.extend(page_texts)
    return regions, texts


def html_from_paddle_regions(regions: list[dict[str, Any]]) -> str:
    """Minimal HTML from Paddle OCR line regions (reading order), css-inlined for LO."""
    blocks = blocks_from_vision_result({"regions": regions})
    parts = [fragment for block in blocks if (fragment := block_to_html(block))]
    return finalize_fragment(parts)


def decode_image_bytes(image: Any, *, scale: float = 1.0) -> Any:
    """Return a numpy RGB array from raw PNG/JPEG bytes, optionally scaled."""
    # Transpose EXIF orientation, then composite transparent pixels onto white.
    # convert('RGB') drops alpha and paints transparent images black-on-black.
    if not isinstance(image, (bytes, bytearray)):
        raise ValueError("image must be raw bytes")
    # Heavy optional venv dependencies: deferred until image decoding runs.
    try:
        from PIL import Image, ImageFile, ImageOps
    except ImportError as exc:
        raise ImportError("Pillow is required to decode image bytes for OCR") from exc
    # LibreOffice still displays JPEGs cut off before EOI; match that tolerance so OCR does not fail on them.
    cast("Any", ImageFile).LOAD_TRUNCATED_IMAGES = True
    import numpy as np

    with Image.open(io.BytesIO(bytes(image))) as raw_img:
        transposed = ImageOps.exif_transpose(raw_img)
        img = transposed if transposed is not None else raw_img
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        elif img.mode.startswith("I;16"):
            # Pillow's convert('RGB') clips I;16* values above 255 to white instead of scaling.
            rgb = Image.fromarray((np.asarray(img) >> 8).astype(np.uint8)).convert("RGB")
        else:
            rgb = img.convert("RGB")
        if scale > 0 and scale != 1.0:
            width, height = rgb.size
            rgb = rgb.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))),
                Image.Resampling.LANCZOS,
            )
        return np.array(rgb)


def _decode_image(image: Any, params: dict[str, Any]) -> Any:
    """Decode image bytes, applying the persisted ``images_scale``."""
    try:
        scale = float(params.get("images_scale") or 1.0)
    except (TypeError, ValueError):
        scale = 1.0
    return decode_image_bytes(image, scale=scale)


def _engine_or_error(factory: Any, params: dict[str, Any], helper: str, fail_log: str) -> tuple[Any, dict[str, Any] | None]:
    """Map inferred ``lang`` to a PP-OCR code and turn constructor failures into error_result; leaving them unhandled aborts the vision call."""
    requested = str(params.get("lang") or "").strip()
    lang = paddle_lang_code(requested)
    if lang is None:
        return None, _language_unsupported(requested, helper)
    try:
        return factory(lang), None
    except ImportError as exc:
        log.exception("PaddleOCR %s import failed", helper)
        root_msg = root_exception_message(exc)
        return None, error_result(
            "PADDLEOCR_UNAVAILABLE",
            (
                f"PaddleOCR failed to load in the vision worker: {root_msg}. "
                "Install paddleocr and paddlepaddle in your venv (Settings → Python): pip install paddleocr paddlepaddle numpy"
            ),
            helper=helper,
            details={"import_error": root_msg},
        )
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc).startswith(_PADDLE_NO_MODEL_PREFIX):
            return None, _language_unsupported(requested or lang, helper)
        log.exception(fail_log)
        return None, error_result("VISION_ERROR", exc_message(exc), helper=helper)


def extract_text(image: Any, params: dict[str, Any]) -> dict[str, Any]:
    helper = "extract_text"
    engine, err = _engine_or_error(_get_paddle_ocr, params, helper, "PaddleOCR constructor failed")
    if err is not None:
        return err

    try:
        image_array = _decode_image(image, params)
        raw_lines = _run_paddle_ocr(engine, image_array)
        regions, texts = _parse_ocr_lines(raw_lines)
    except Exception as exc:
        log.exception("extract_text OCR failed")
        return error_result("VISION_ERROR", exc_message(exc), helper=helper)

    try:
        html = html_from_paddle_regions(regions)
    except ImportError as exc:
        if is_css_inline_import_error(exc):
            return css_inline_unavailable_result(helper)
        raise
    full_text = "\n".join(texts)
    warnings: list[str] = []
    if not full_text:
        warnings.append("No text detected.")

    mean_confidence = sum(r["confidence"] for r in regions) / len(regions) if regions else 0.0

    return ok_result(
        helper,
        html=html,
        full_text=full_text,
        regions=regions,
        metrics={
            "line_count": len(texts),
            "mean_confidence": mean_confidence,
            "engine": "paddle",
            "ocr_backend": "paddleocr",
        },
        warnings=warnings,
    )


def _positive_span(value: str | None) -> int:
    text = "" if value is None else str(value).strip()
    try:
        parsed = int(text) if text else 0
    except ValueError:
        parsed = 0
    # Clamp to MAX_TABLE_ROWS; a huge rowspan/colspan would otherwise allocate/hang before truncation.
    return min(parsed, MAX_TABLE_ROWS) if parsed > 0 else 1


class _HtmlTableParser(HTMLParser):
    """PP-Structure table HTML as origin cells with colspan/rowspan.

    Spans are kept so a merged header covers its columns.
    Covered slots are skipped; ``table_from_span_cells`` builds the grid.
    """

    _in_cell: bool
    _row: int
    _col: int
    _pending_rowspan: int
    _pending_colspan: int
    _table_depth: int

    def __init__(self) -> None:
        super().__init__()
        self.cells: list[dict[str, Any]] = []
        self._row = -1
        self._col = 0
        self._cell_parts: list[str] = []
        self._in_cell = False
        self._pending_rowspan = 1
        self._pending_colspan = 1
        self._covered: set[tuple[int, int]] = set()
        self._table_depth = 0

    def _finish_cell(self) -> None:
        if not self._in_cell:
            return
        self._in_cell = False
        rowspan = self._pending_rowspan
        colspan = self._pending_colspan
        origin = (self._row, self._col)
        self.cells.append(
            {
                "text": " ".join("".join(self._cell_parts).replace("\xa0", " ").split()),
                "start_row_offset_idx": self._row,
                "start_col_offset_idx": self._col,
                "row_span": rowspan,
                "col_span": colspan,
            }
        )
        for row_idx in range(self._row, self._row + rowspan):
            for col_idx in range(self._col, self._col + colspan):
                if (row_idx, col_idx) != origin:
                    self._covered.add((row_idx, col_idx))
        self._col += colspan

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Nested tables must not reset the outer cell; their text is folded into a space.
        if tag == "table":
            self._table_depth += 1
            if self._table_depth > 1 and self._in_cell:
                self._cell_parts.append(" ")
            return
        if self._table_depth > 1:
            return
        if tag == "br":
            if self._in_cell:
                self._cell_parts.append(" ")
            return
        if tag == "tr":
            self._finish_cell()
            self._row += 1
            self._col = 0
        elif tag in ("td", "th"):
            self._finish_cell()
            if self._row < 0:
                self._row = 0
            while (self._row, self._col) in self._covered:
                self._col += 1
            attr_map = dict(attrs)
            self._pending_rowspan = _positive_span(attr_map.get("rowspan"))
            self._pending_colspan = _positive_span(attr_map.get("colspan"))
            self._in_cell = True
            self._cell_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            if self._table_depth == 1:
                self._finish_cell()
            if self._table_depth > 0:
                self._table_depth -= 1
            return
        if self._table_depth > 1:
            return
        if tag in ("td", "th", "tr"):
            self._finish_cell()

    def handle_data(self, data: str) -> None:
        if self._in_cell and self._table_depth <= 1:
            self._cell_parts.append(data)

    def close(self) -> None:
        super().close()
        self._finish_cell()


def _table_from_html(html: str, *, name: str) -> dict[str, Any] | None:
    parser = _HtmlTableParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return None
    if not parser.cells:
        return None
    num_rows = max(int(c["start_row_offset_idx"]) + int(c["row_span"]) for c in parser.cells)
    # table_from_span_cells caps kept body rows but not columns; bounding width to MAX_TABLE_ROWS (200)
    # caps the grid it allocates (num_cols x kept rows). Dropped columns are not reported in truncated.
    num_cols = min(MAX_TABLE_ROWS, max(int(c["start_col_offset_idx"]) + int(c["col_span"]) for c in parser.cells))
    return table_from_span_cells(parser.cells, num_rows, num_cols, name=name)


def _text_from_structure_res(res: Any) -> str:
    if res is None:
        return ""
    if isinstance(res, str):
        return res.strip()
    if isinstance(res, dict):
        for key in ("text", "content", "markdown"):
            val = res.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        html = res.get("html")
        if isinstance(html, str) and html.strip():
            # Table HTML is handled separately—skip table markup here so it is not escaped into a second <p>.
            if "<table" in html.lower():
                return ""
            return html.strip()
        return ""
    if isinstance(res, list):
        parts: list[str] = []
        for item in res:
            if isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text:
                    parts.append(str(text).strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n".join(parts)
    return str(res).strip()


def _table_from_structure_res(res: Any, *, name: str) -> dict[str, Any] | None:
    if res is None:
        return None
    if isinstance(res, dict):
        html = res.get("html")
        if isinstance(html, str) and html.strip():
            table = _table_from_html(html, name=name)
            if table:
                return table
        cell_block = res.get("cell_bbox") or res.get("cells")
        if isinstance(cell_block, list) and cell_block:
            rows = []
            for row in cell_block:
                if isinstance(row, list):
                    rows.append([str(c.get("text", c) if isinstance(c, dict) else c) for c in row])
            if rows:
                columns = rows[0]
                data = rows[1:] if len(rows) > 1 else []
                return {
                    "name": name,
                    "columns": columns,
                    "rows": data[:MAX_TABLE_ROWS],
                    "truncated": len(data) > MAX_TABLE_ROWS,
                    "total_rows": len(data),
                }
    return None


def _v3_block_fields(block: Any) -> tuple[str, str, Any]:
    """``block_label`` / ``block_content`` / ``block_bbox``, or a LayoutBlock."""
    if isinstance(block, dict):
        label = block.get("block_label")
        content = block.get("block_content")
        bbox = block.get("block_bbox")
        label = block.get("label") if label is None else label
        content = block.get("content") if content is None else content
        bbox = block.get("bbox") if bbox is None else bbox
    else:
        label = getattr(block, "label", None)
        content = getattr(block, "content", None)
        bbox = getattr(block, "bbox", None)
    label_text = str(label).strip().lower() if label else "text"
    content_text = "" if content is None else str(content).strip()
    return label_text, content_text, bbox


def _v3_table_html(item: Any) -> str:
    for source in _dict_views(item):
        inner = source.get("res")
        if isinstance(inner, dict):
            source = inner
        html = source.get("pred_html")
        if not isinstance(html, str):
            html = source.get("html")
        if isinstance(html, str) and html.strip():
            return html
    return ""


def _is_v3_block(block: Any) -> bool:
    """True for ``block_label`` dicts and LayoutBlock, not a 2.x ``{type, bbox, res}``."""
    if isinstance(block, dict):
        return any(key in block for key in ("block_label", "block_content", "block_bbox"))
    if isinstance(block, (list, tuple, str, bytes)):
        return False
    return hasattr(block, "label") and hasattr(block, "content")


def _v3_structure_payload(obj: Any) -> dict[str, Any] | None:
    """PP-Structure v3 page payload, or None when *obj* is not one."""
    payload = _paddle_payload(obj)
    if not isinstance(payload, dict):
        return None
    # ``table_res_list`` exists only on PPStructureV3 pages (``pred_html``).
    if "table_res_list" in payload:
        return payload
    blocks = payload.get("parsing_res_list")
    if not isinstance(blocks, list):
        return None
    # A bare ``parsing_res_list`` of 2.x regions is unwrapped by the caller.
    # 3.x blocks use block_label / block_content / block_bbox (or LayoutBlock attributes).
    if not blocks or _is_v3_block(blocks[0]):
        return payload
    return None


def _parse_v3_structure_page(
    payload: dict[str, Any],
    *,
    table_index: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], int]:
    """One PPStructureV3 page: layout blocks plus ``table_res_list`` HTML."""
    htmls = [_v3_table_html(item) for item in _seq(payload.get("table_res_list"))]
    # Keep empty HTML slots. Dropping them with `if html` shifts indices, so
    # later tables attach to the wrong HTML or run out of slots. table_res_list
    # indices must line up 1:1 with table blocks.
    html_at = 0
    blocks: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    text_parts: list[str] = []

    def _take_table(html: str) -> dict[str, Any] | None:
        nonlocal table_index
        if "<table" not in html.lower():
            return None
        table = _table_from_html(html, name=f"table_{table_index + 1}")
        if not table:
            return None
        table_index += 1
        tables.append(table)
        text_parts.extend(table_to_tsv_lines(table))
        return table

    for block in _seq(payload.get("parsing_res_list")):
        label, content, bbox = _v3_block_fields(block)
        box = bbox_to_xywh(bbox) if bbox is not None else [0, 0, 0, 0]
        if label == "table":
            if html_at < len(htmls):
                html = htmls[html_at]
                html_at += 1
            else:
                html = ""
            if not html.strip():
                html = content
            _take_table(html)
            # Table HTML is the grid (``tables[]``), not block prose. Same rule
            # as ``_text_from_structure_res`` for a 2.x ``res.html`` table.
            blocks.append({"type": "table", "text": "", "box": box})
            continue
        if not content:
            continue
        blocks.append({"type": label or "text", "text": content, "box": box})
        text_parts.append(content)

    for html in htmls[html_at:]:
        if _take_table(html) is None:
            continue
        blocks.append({"type": "table", "text": "", "box": [0, 0, 0, 0]})

    return blocks, tables, text_parts, table_index


def _normalize_structure_pages(raw: Any) -> list[Any]:
    """Flatten Paddle 2.x per-page region lists; keep 3.x Result pages intact for ``_parse_v3_structure_page``.

    PPStructureV3.predict() yields per-page Results (often a generator). The old
    normalizer peeled ``parsing_res_list`` off that dict and dropped
    ``table_res_list``. LayoutBlock entries are not ``{type, bbox, res}``, so
    ``_parse_structure_output`` then returned no blocks, tables, or HTML.
    """
    if isinstance(raw, Iterator):
        raw = [page for page in raw if page is not None]
    if raw is None:
        return []
    if isinstance(raw, tuple):
        raw = list(raw)
    if _v3_structure_payload(raw) is not None:
        return [raw]
    if isinstance(raw, dict):
        for key in ("layout_parsing_result", "parsing_res_list", "result", "res"):
            inner = raw.get(key)
            if isinstance(inner, list):
                return inner
        return [raw]
    if isinstance(raw, list):
        if raw and all(isinstance(page, list) for page in raw):
            return [region for page in raw for region in page]
        return raw
    return [raw]


def _parse_structure_output(raw_pages: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    blocks: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    text_parts: list[str] = []
    table_index = 0

    for item in raw_pages:
        payload = _v3_structure_payload(item)
        if payload is not None:
            page_blocks, page_tables, page_text, table_index = _parse_v3_structure_page(payload, table_index=table_index)
            blocks.extend(page_blocks)
            tables.extend(page_tables)
            text_parts.extend(page_text)
            continue
        if not isinstance(item, dict):
            continue
        block_type = str(item.get("type") or item.get("label") or "block").strip().lower()
        bbox = item.get("bbox") or item.get("box") or item.get("coordinate")
        res = item.get("res") if "res" in item else item.get("result")
        box = bbox_to_xywh(bbox) if bbox is not None else [0, 0, 0, 0]

        if block_type == "table" or (isinstance(res, dict) and "html" in res):
            table_index += 1
            table = _table_from_structure_res(res, name=f"table_{table_index}")
            if table:
                tables.append(table)
                text_parts.extend(table_to_tsv_lines(table))
            block_text = _text_from_structure_res(res)
            blocks.append({"type": "table", "text": block_text, "box": box})
            continue

        block_text = _text_from_structure_res(res)
        if not block_text and isinstance(item.get("text"), str):
            block_text = item["text"].strip()
        blocks.append({"type": block_type or "text", "text": block_text, "box": box})
        if block_text:
            text_parts.append(block_text)

    return blocks, tables, text_parts


def _get_pp_structure(lang: str = "en") -> Any:
    """Lazy-init one PPStructureV3 instance per worker process."""
    global _pp_structure_engine, _pp_structure_lang
    if _pp_structure_engine is not None and _pp_structure_lang == lang:
        return _pp_structure_engine
    try:
        paddleocr_mod = importlib.import_module("paddleocr")
        structure_cls = paddleocr_mod.PPStructureV3
    except (ImportError, AttributeError) as exc:
        raise ImportError("PPStructureV3 is not available") from exc
    # show_log is not a PPStructureV3 parameter. It lands in **kwargs, and
    # PaddleX raises ValueError: Unknown argument: show_log, so
    # extract_structure never starts on 3.x.
    # Pass lang and cache one engine per lang. Callers turn constructor
    # exceptions into error_result.
    _pp_structure_engine = structure_cls(
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_table_recognition=True,
        lang=lang,
    )
    _pp_structure_lang = lang
    return _pp_structure_engine


def html_from_paddle_structure(
    blocks: list[dict[str, Any]],
    tables: list[dict[str, Any]],
) -> str:
    """Build HTML from Paddle PP-Structure blocks and parsed tables, css-inlined for LO."""
    parts: list[str] = []
    for block in blocks:
        block_type = str(block.get("type") or "text").strip().lower()
        text = str(block.get("text") or "").strip()
        # Tables come from ``tables`` below. Skip empty text or raw ``<table>``
        # markup so it is not escaped into a second ``<p>``; plain prose on a
        # table block is kept.
        if block_type == "table" and (not text or "<table" in text.lower()):
            continue
        fragment = block_to_html(block)
        if fragment:
            parts.append(fragment)

    parts.extend(tables_to_html(tables))
    return finalize_fragment(parts)


def extract_structure(image: Any, params: dict[str, Any]) -> dict[str, Any]:
    helper = "extract_structure"
    engine, err = _engine_or_error(_get_pp_structure, params, helper, "PPStructure constructor failed")
    if err is not None:
        return err

    try:
        image_array = _decode_image(image, params)
        if not hasattr(engine, "predict"):
            raise RuntimeError("PPStructureV3 engine has no predict method")
        raw_pages = _normalize_structure_pages(engine.predict(image_array))
        blocks, tables, text_parts = _parse_structure_output(raw_pages)
    except Exception as exc:
        log.exception("extract_structure failed")
        return error_result("VISION_ERROR", exc_message(exc), helper=helper)

    full_text = "\n".join(text_parts)
    try:
        html = html_from_paddle_structure(blocks, tables)
    except ImportError as exc:
        if is_css_inline_import_error(exc):
            return css_inline_unavailable_result(helper)
        raise
    warnings: list[str] = []
    if not full_text and not tables and not blocks:
        warnings.append("No structure detected.")

    return ok_result(
        helper,
        html=html,
        full_text=full_text,
        blocks=blocks,
        tables=tables,
        metrics={
            "block_count": len(blocks),
            "table_count": len(tables),
            "engine": "paddle",
            "ocr_backend": "ppstructure",
        },
        warnings=warnings,
    )
