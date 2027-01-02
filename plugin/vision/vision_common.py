# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared helpers for trusted vision backends (Paddle, Docling)."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import re
import struct
import zlib
from typing import Any

from plugin.framework.constants import TESSERACT_PROGRAMS

log = logging.getLogger(__name__)

HELPER_NAMES = frozenset({"extract_text", "extract_structure"})

# Loads the Docling models for a params set; not an OCR helper.
LOAD_MODELS_HELPER = "load_models"

DEFAULT_ENGINE = "docling"
ENGINES = frozenset({"docling", "paddle"})
DEFAULT_OCR_BACKEND = "rapidocr"

# Floor 2.145: iso: language tags arrived in 2.127, RapidOCR model_size in 2.133, and detect_orientation in 2.145.
DOCLING_MIN_VERSION: tuple[int, int] = (2, 145)
DOCLING_REQUIREMENT = "docling>=%d.%d" % DOCLING_MIN_VERSION


def docling_too_old(version: str) -> bool:
    """True when *version* is below DOCLING_MIN_VERSION; a string without major.minor is not."""
    match = re.match(r"(\d+)\.(\d+)", version)
    return match is not None and (int(match[1]), int(match[2])) < DOCLING_MIN_VERSION

# Financial statements and comparison tables often exceed 50 body rows.
MAX_TABLE_ROWS = 200

# plugin.framework.ipc.DEFAULT_MAX_PAYLOAD_BYTES is 16 MiB. Leave 1 MiB for the
# spec/context pickle wrapper so a max-size image still fits in one frame.
VISION_IMAGE_MAX_BYTES = 15 * 1024 * 1024

# PDF magic so corpus / nearby-file bytes can skip the image OCR raster path.
_PDF_MAGIC = b"%PDF"

# Docling sizes an image page as pixels * 72 / dpi (_ImagePageBackend.get_size in
# docling/backend/image_backend.py). 72 DPI makes one pixel one point, so
# regions[].box stay in pixels of the exported image and OCR scale 3 cannot
# inflate a low-DPI crop into a huge bitmap. PNG pHYs is pixels per metre;
# 2835 is the integer Pillow and LibreOffice write for 72 DPI.
_OCR_EXPORT_DPI = 72
_OCR_PNG_PPM = 2835
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JFIF_APP0 = b"JFIF\0"

# Config keys merged from Settings → vision.* before template param overrides.
VISION_CONFIG_KEYS = ("ocr_backend", "quality", "images_scale", "text_score", "force_full_page_ocr", "document_timeout", "artifacts_path", "delete_image_after_insert")


def merge_vision_params(template_params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply persisted vision.* settings defaults; template params win on conflict."""
    merged: dict[str, Any] = {}
    try:
        # Host-only boundary: vision_common also runs in the venv and compute_service.
        from plugin.framework.config import get_config

        for key in VISION_CONFIG_KEYS:
            val = get_config(f"vision.{key}")
            if val is not None and val != "":
                merged[key] = val
    except Exception:
        log.exception("Failed to load vision.* configuration settings")
    if template_params is not None:
        merged.update(template_params)
    return merged


def resolve_delete_image_after_insert(template_params: dict[str, Any] | None = None) -> bool:
    """Return True when the source image should be removed after a successful OCR insert."""
    merged = merge_vision_params(template_params)
    return vision_bool(merged.get("delete_image_after_insert"), False)


def ok_result(helper: str, **payload: Any) -> dict[str, Any]:
    return {"status": "ok", "helper": helper, **payload}


def error_result(code: str, message: str, *, helper: str | None = None, details: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"status": "error", "code": code, "message": message}
    if helper:
        out["helper"] = helper
    if details:
        out["details"] = details
    return out


def root_exception_message(exc: BaseException) -> str:
    """Return the message of the innermost ``__cause__`` in an exception chain."""
    root = exc
    while root.__cause__ is not None:
        root = root.__cause__
    return str(root)


def is_css_inline_import_error(exc: BaseException) -> bool:
    msg = root_exception_message(exc).lower()
    return "css_inline" in msg or "css-inline" in msg


CSS_INLINE_INSTALL_CMD = "pip install css-inline"


def css_inline_unavailable_result(helper: str) -> dict[str, Any]:
    return error_result("CSS_INLINE_UNAVAILABLE", f"Install css-inline in your venv (Settings → Python): {CSS_INLINE_INSTALL_CMD}", helper=helper)


def _ltrb_to_xywh(l: float, t: float, r: float, b: float, coord_origin: str, page_height: float | None) -> list[int]:  # noqa: E741
    """Docling l/t/r/b to [x, y, w, h]; flips BOTTOMLEFT y only when page_height is known."""
    w = max(0, r - l)
    if coord_origin in ("BOTTOMLEFT", "BOTTOM_LEFT") or t > b:
        h = max(0, abs(t - b))
        top_y = (page_height - max(t, b)) if page_height is not None else min(t, b)
    else:
        h = max(0, b - t)
        top_y = t
    return [int(l), int(top_y), int(w), int(h)]


def normalize_coord_origin(origin: Any) -> str:
    """Normalize a Docling coord_origin enum or string to an uppercased name."""
    return str(getattr(origin, "name", origin) or "").strip().upper()


def _docling_ltrb(bbox: Any) -> tuple[float, float, float, float, str] | None:
    """(l, t, r, b, coord_origin) for a Docling dict/object box, else None."""
    if isinstance(bbox, dict):
        if all(k in bbox for k in ("l", "t", "r", "b")):
            origin = normalize_coord_origin(bbox.get("coord_origin"))
            return (float(bbox["l"]), float(bbox["t"]), float(bbox["r"]), float(bbox["b"]), origin)
        return None
    if all(hasattr(bbox, name) for name in ("l", "t", "r", "b")):
        origin = normalize_coord_origin(getattr(bbox, "coord_origin", None))
        return (float(bbox.l), float(bbox.t), float(bbox.r), float(bbox.b), origin)
    return None


def _box_to_xywh(box_points: Any) -> list[int]:
    """Convert quadrilateral corner points to [x, y, w, h] in PNG pixel space."""
    xs: list[float] = []
    ys: list[float] = []
    for point in box_points:
        xs.append(float(point[0]))
        ys.append(float(point[1]))
    if not xs or not ys:
        return [0, 0, 0, 0]
    x_min = int(min(xs))
    y_min = int(min(ys))
    x_max = int(max(xs))
    y_max = int(max(ys))
    return [x_min, y_min, max(0, x_max - x_min), max(0, y_max - y_min)]


def bbox_to_xywh(bbox: Any, *, page_height: float | None = None) -> list[int]:
    """Normalize to [x, y, w, h].

    Accepts Docling l/t/r/b dicts and objects, with optional coord_origin /
    page_height flipping, bare 4-number [x1, y1, x2, y2] xyxy sequences (list,
    tuple, numpy row), and quadrilateral corner lists. Malformed input returns
    [0, 0, 0, 0].
    """
    try:
        ltrb = _docling_ltrb(bbox)
        if ltrb is not None:
            l, t, r, b, origin = ltrb  # noqa: E741
            return _ltrb_to_xywh(l, t, r, b, origin, page_height)
        if isinstance(bbox, dict):
            return [0, 0, 0, 0]

        if len(bbox) == 0:
            return [0, 0, 0, 0]
        try:
            x0 = float(bbox[0])
        except (TypeError, ValueError):
            return _box_to_xywh(bbox)
        if len(bbox) != 4:
            return [0, 0, 0, 0]
        y0 = float(bbox[1])
        x1 = float(bbox[2])
        y1 = float(bbox[3])
        return [int(x0), int(y0), int(max(0, x1 - x0)), int(max(0, y1 - y0))]
    except (TypeError, ValueError, OverflowError, IndexError, KeyError):
        log.debug("bbox_to_xywh: malformed box %r", bbox)
        return [0, 0, 0, 0]


def docling_document_timeout(params: dict[str, Any]) -> float:
    """Return Docling's document_timeout in seconds; 0.0 means no limit.

    A missing, non-numeric, non-finite or non-positive value counts as 0.0, so
    the host RPC budget and the Docling pipeline read the same value.
    """
    raw = params.get("document_timeout")
    try:
        value = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def resolve_engine(params: dict[str, Any]) -> str:
    """Resolve vision engine name, raising ValueError on unknown engines.

    An unknown name raises so a typo such as ``padle`` is reported instead of
    silently running Docling.
    """
    raw = params.get("engine")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ENGINE
    engine = str(raw).strip().lower()
    if engine not in ENGINES:
        raise ValueError(f"Unknown vision engine {engine!r}; expected one of {sorted(ENGINES)}")
    return engine


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(kind + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)


def _neutral_png_bytes(data: bytes) -> bytes:
    """Replace or insert a 72 DPI pHYs chunk; return *data* unchanged if the PNG walk fails."""
    pos = len(_PNG_SIG)
    chunks: list[tuple[bytes, bytes]] = []
    saw_iend = False
    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(data):
            return data
        body = data[pos + 8 : pos + 8 + length]
        crc = int.from_bytes(data[pos + 8 + length : end], "big")
        if (zlib.crc32(kind + body) & 0xFFFFFFFF) != crc:
            return data
        if not chunks and kind != b"IHDR":
            return data
        if kind != b"pHYs":
            chunks.append((kind, body))
        pos = end
        if kind == b"IEND":
            saw_iend = True
            break
    if not chunks or not saw_iend:
        return data
    phys = struct.pack(">IIB", _OCR_PNG_PPM, _OCR_PNG_PPM, 1)
    out = [_PNG_SIG]
    for kind, body in chunks:
        out.append(_png_chunk(kind, body))
        if kind == b"IHDR":
            out.append(_png_chunk(b"pHYs", phys))
    return b"".join(out)


def _neutral_jpeg_bytes(data: bytes) -> bytes:
    """Set JFIF density to 72 DPI, inserting APP0 when the file has none.

    Returns *data* unchanged if the marker walk fails.
    """
    if len(data) < 4:
        return data
    out = [data[:2]]
    pos = 2
    end_pos = len(data)
    saw_jfif = False
    while True:
        if pos + 2 > end_pos or data[pos] != 0xFF:
            return data
        marker = data[pos + 1]
        if marker == 0xFF:
            return data
        if marker == 0xDA:
            if not saw_jfif:
                out.insert(
                    1,
                    b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x01"
                    + struct.pack(">HH", _OCR_EXPORT_DPI, _OCR_EXPORT_DPI)
                    + b"\x00\x00",
                )
            out.append(data[pos:])
            return b"".join(out)
        if pos + 4 > end_pos:
            return data
        seg_len = int.from_bytes(data[pos + 2 : pos + 4], "big")
        seg_end = pos + 2 + seg_len
        if seg_len < 2 or seg_end > end_pos:
            return data
        payload = data[pos + 4 : seg_end]
        if marker == 0xE0 and payload.startswith(_JFIF_APP0) and len(payload) >= 12:
            payload = payload[:7] + b"\x01" + struct.pack(">HH", _OCR_EXPORT_DPI, _OCR_EXPORT_DPI) + payload[12:]
            out.append(bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload)
            saw_jfif = True
        else:
            out.append(data[pos:seg_end])
        pos = seg_end


def neutral_ocr_image_bytes(data: bytes) -> bytes:
    """Stamp PNG pHYs or JPEG JFIF density at 72 DPI; leave PDF and other bytes unchanged."""
    if data.startswith(_PNG_SIG):
        return _neutral_png_bytes(data)
    if data[:2] == b"\xff\xd8":
        return _neutral_jpeg_bytes(data)
    return data


def detect_vision_input_format(data: Any, params: dict[str, Any] | None = None) -> str:
    """Return ``pdf`` or ``image`` for trusted vision bytes.

    ``params["format"]`` of ``pdf`` / ``image`` wins; ``auto`` (default) sniffs
    PDF magic so vector PDFs use Docling's PDF backend instead of IMAGE OCR.
    """
    explicit = str((params or {}).get("format") or "auto").strip().lower()
    if explicit in ("pdf", "image"):
        return explicit
    if isinstance(data, (bytes, bytearray)) and bytes(data[:4]) == _PDF_MAGIC:
        return "pdf"
    return "image"


def resolve_ocr_backend(params: dict[str, Any]) -> str:
    return str(params.get("ocr_backend") or "").strip().lower() or DEFAULT_OCR_BACKEND


@dataclass(frozen=True, slots=True)
class OcrBackend:
    """One ocr_backend id: the Docling OcrOptions class it builds and what must be installed for it."""

    options_class: str  # attribute of docling.datamodel.pipeline_options
    modules: tuple[str, ...] = ()  # imports that must succeed in the venv: `module`, or `module:attribute` when the module loads the attribute lazily
    programs: tuple[str, ...] = ()  # Tesseract CLI: names/paths tried in order with shutil.which
    install_hint: str = ""
    rapidocr_engine: str = ""  # RapidOcrOptions.backend; "" for non-RapidOCR rows
    # OcrOptions field that takes the text_score setting (RapidOCR text_score, EasyOCR confidence_threshold);
    # empty when the engine has no recognition-confidence filter.
    threshold_field: str = ""
    # sys.platform value the engine runs on ("" = any). Docling's OcrMacModel.__init__
    # (models/stages/ocr/ocr_mac_model.py) refuses anything but "darwin", and
    # NemotronOcrModel.validate_runtime (models/stages/ocr/nemotron_ocr_model.py:223)
    # refuses anything but "linux".
    sys_platform: str = ""
    # Start of the ImportError/RuntimeError message Docling's model __init__ raises when the
    # engine passed pre-flight but cannot start (broken dependency, program that does not run).
    startup_errors: tuple[str, ...] = ()


def _rapidocr(engine: str, module: str, pip_name: str) -> OcrBackend:
    return OcrBackend(
        "RapidOcrOptions",
        # rapidocr/__init__.py loads RapidOCR lazily via __getattr__, so importing rapidocr alone misses broken cv2.
        ("rapidocr:RapidOCR", module),
        install_hint=f"pip install rapidocr {pip_name}",
        rapidocr_engine=engine,
        threshold_field="text_score",
    )


# vision_docling runs these engines and venv_diagnostics derives its Test probe from them.
OCR_BACKENDS: dict[str, OcrBackend] = {
    "rapidocr": _rapidocr("onnxruntime", "onnxruntime", "onnxruntime"),
    "rapidocr_openvino": _rapidocr("openvino", "openvino", "openvino"),
    "rapidocr_paddle": _rapidocr("paddle", "paddle", "paddlepaddle"),
    "rapidocr_torch": _rapidocr("torch", "torch", "torch"),
    "easyocr": OcrBackend(
        "EasyOcrOptions",
        ("easyocr",),
        install_hint="pip install easyocr",
        threshold_field="confidence_threshold",
    ),
    "tesseract": OcrBackend(
        "TesseractCliOcrOptions",
        programs=TESSERACT_PROGRAMS,
        install_hint=(
            "Install the Tesseract OCR program with its eng and osd language data (Linux: your package manager; "
            "macOS: Homebrew or MacPorts; Windows: the UB Mannheim installer). WriterAgent looks for tesseract "
            "on PATH and in its default install folder."
        ),
        startup_errors=("Tesseract is not available",),
    ),
    "nemotron": OcrBackend(
        "NemotronOcrOptions",
        # Namespace package, so its real import failure arrives through startup_errors.
        ("nemotron_ocr",),
        # startup_errors below still catches non-x86_64 Linux ("only supported on x86_64 machines").
        sys_platform="linux",
        install_hint=(
            "Nemotron OCR runs in a Python venv set up for it: Linux x86_64 with an NVIDIA GPU, a CUDA build "
            "of PyTorch, and pip install nemotron-ocr (Docling 2.151 also checks for Python 3.12 and CUDA 13). "
            "Point Settings → Python at that venv."
        ),
        # NemotronOcrModel.validate_runtime (docling/models/stages/ocr/nemotron_ocr_model.py) raises RuntimeError
        # for the platform, Python, CUDA and device checks; NemotronOcrModel.__init__ re-raises a failed
        # nemotron_ocr.inference import as "Nemotron OCR is not installed".
        startup_errors=("Nemotron OCR is not installed", "Nemotron OCR is only supported", "Nemotron OCR requires"),
    ),
    "ocrmac": OcrBackend(
        "OcrMacOptions",
        # ocrmac/__init__.py imports nothing, so importing ocrmac alone misses broken pyobjc.
        ("ocrmac.ocrmac",),
        sys_platform="darwin",
        install_hint="Apple Vision OCR runs only on macOS; there, run pip install ocrmac in the Python venv.",
        startup_errors=("Apple Vision did not report any recognition language",),
    ),
}


def ocr_backend_options(_services: Any = None) -> list[dict[str, Any]]:
    """Return ocr_backend options annotated with ``OcrBackend.sys_platform``.

    Reads labels from module.yaml so ``OcrBackend.sys_platform`` stays the single
    owner of OS compatibility and the dialog filter cannot drift from pre-flight.
    """
    # Host-only boundary: vision_common is also imported in the user venv where chatbot is absent.
    from plugin.chatbot.settings_fields import find_module_manifest

    vision = find_module_manifest("vision")
    raw_opts = ((vision or {}).get("config") or {}).get("ocr_backend", {}).get("options") or []
    out: list[dict[str, Any]] = []
    for opt in raw_opts:
        if not isinstance(opt, dict):
            continue
        entry: dict[str, Any] = dict(opt)
        backend = OCR_BACKENDS.get(str(entry.get("value", "")).strip().lower())
        if backend and backend.sys_platform:
            entry["platforms"] = [backend.sys_platform]
        out.append(entry)
    return out


def ocr_module_package(entry: str) -> str:
    """Return the top-level package name of an OcrBackend.modules entry."""
    return entry.partition(":")[0].partition(".")[0]


def vision_bool(value: Any, default: bool) -> bool:
    """Parse an OCR/vision boolean parameter strictly, falling back to default."""
    # Allowlist both ways: LLM-supplied params like "none" must not turn on a default-False flag such as delete_image_after_insert.
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
        return default
    return default


def fallback_engine_enabled(params: dict[str, Any]) -> bool:
    return vision_bool(params.get("fallback_engine"), True)


def _cell_text(cell: Any) -> str:
    if isinstance(cell, dict):
        return str(cell.get("text") or cell.get("value") or "").strip()
    return str(getattr(cell, "text", "") or "").strip()


def _cell_int(cell: Any, *names: str, default: int = 0) -> int:
    for name in names:
        value = cell.get(name) if isinstance(cell, dict) else getattr(cell, name, None)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return default


def table_from_span_cells(
    cells: list[Any],
    num_rows: int,
    num_cols: int,
    *,
    name: str,
) -> dict[str, Any] | None:
    """Build a rectangular table dict with spans from cell objects with row/col offsets."""
    if num_rows <= 0 or num_cols <= 0:
        return None
    # Row 0 is the header and kept body rows are min(num_rows - 1, MAX_TABLE_ROWS).
    # Allocate only kept rows; clip rowspan to last_kept (with MAX_TABLE_ROWS == 2,
    # a header span covering every kept body row has rowspan last_kept + 1 == 3).
    last_kept = min(num_rows - 1, MAX_TABLE_ROWS)
    grid: list[list[str]] = [["" for _unused in range(num_cols)] for _unused2 in range(last_kept + 1)]
    spans: list[dict[str, int]] = []
    for cell in cells:
        row = _cell_int(cell, "start_row_offset_idx", "start_row", default=-1)
        col = _cell_int(cell, "start_col_offset_idx", "start_col", default=-1)
        if row < 0 or col < 0 or row > last_kept or col >= num_cols:
            continue
        grid[row][col] = _cell_text(cell)
        rowspan = max(_cell_int(cell, "row_span", default=1), 1)
        colspan = max(_cell_int(cell, "col_span", default=1), 1)
        max_rowspan = last_kept - row + 1
        if rowspan > max_rowspan:
            rowspan = max_rowspan
        if rowspan <= 1 and colspan <= 1:
            continue
        spans.append({"row": row, "col": col, "rowspan": rowspan, "colspan": colspan})
    total_rows = max(0, num_rows - 1)
    truncated = total_rows > MAX_TABLE_ROWS
    out: dict[str, Any] = {
        "name": name,
        "columns": list(grid[0]),
        "rows": [list(row) for row in grid[1:]],
        "spans": spans,
        "truncated": truncated,
        "total_rows": total_rows,
    }
    if truncated:
        out["hint"] = "Table shows the first rows of total_rows."
    return out


def table_to_tsv_lines(table: dict[str, Any]) -> list[str]:
    """Format a table dict into TSV lines, preserving empty cells to avoid column misalignment."""
    lines: list[str] = []
    cols = table.get("columns")
    if isinstance(cols, list) and cols:
        lines.append("\t".join(str(c) for c in cols))
    for row in table.get("rows") or []:
        if isinstance(row, list):
            lines.append("\t".join(str(c) for c in row))
    return lines
