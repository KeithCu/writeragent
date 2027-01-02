# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for shared vision helper utilities."""

from __future__ import annotations

from enum import Enum
from unittest.mock import MagicMock, patch

import pytest

from plugin.vision.vision_common import (
    MAX_TABLE_ROWS,
    bbox_to_xywh,
    css_inline_unavailable_result,
    detect_vision_input_format,
    docling_document_timeout,
    is_css_inline_import_error,
    merge_vision_params,
    neutral_ocr_image_bytes,
    resolve_engine,
    root_exception_message,
    table_from_span_cells,
    table_to_tsv_lines,
)
from plugin.tests.testing_utils import png_bytes


def test_detect_vision_input_format_pdf_magic():
    assert detect_vision_input_format(b"%PDF-1.7\n%", {}) == "pdf"
    assert detect_vision_input_format(b"\x89PNG\r\n", {}) == "image"
    assert detect_vision_input_format(b"%PDF-1.4", {"format": "image"}) == "image"
    assert detect_vision_input_format(b"not-pdf", {"format": "pdf"}) == "pdf"
    assert detect_vision_input_format(b"%PDF", {"format": "auto"}) == "pdf"


def _png_phys(data: bytes) -> tuple[int, int, int] | None:
    pos = 8
    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        if kind == b"pHYs" and length == 9:
            return int.from_bytes(body[0:4], "big"), int.from_bytes(body[4:8], "big"), body[8]
        pos += 12 + length
    return None


def _jpeg_jfif_density(data: bytes) -> tuple[int, int, int] | None:
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xDA:
            return None
        seglen = int.from_bytes(data[pos + 2 : pos + 4], "big")
        payload = data[pos + 4 : pos + 2 + seglen]
        if marker == 0xE0 and payload[:5] == b"JFIF\0" and len(payload) >= 12:
            return payload[7], int.from_bytes(payload[8:10], "big"), int.from_bytes(payload[10:12], "big")
        pos += 2 + seglen
    return None


def _jpeg_with_jfif(units: int, xdensity: int, ydensity: int) -> bytes:
    payload = b"JFIF\0\x01\x01" + bytes((units,)) + xdensity.to_bytes(2, "big") + ydensity.to_bytes(2, "big") + b"\x00\x00"
    app0 = b"\xff\xe0" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + app0 + b"\xff\xda\x00\x08scan\xff\xd9"


def test_neutral_ocr_image_bytes_stamps_png_and_jpeg_at_72_dpi():
    png = png_bytes(8, 4)
    stamped_png = neutral_ocr_image_bytes(png)
    assert _png_phys(stamped_png) == (2835, 2835, 1)
    assert stamped_png != png

    low = _jpeg_with_jfif(1, 2, 2)
    high = _jpeg_with_jfif(1, 300, 300)
    assert _jpeg_jfif_density(neutral_ocr_image_bytes(low)) == (1, 72, 72)
    assert _jpeg_jfif_density(neutral_ocr_image_bytes(high)) == (1, 72, 72)

    bare = b"\xff\xd8\xff\xda\x00\x08scan\xff\xd9"
    assert _jpeg_jfif_density(neutral_ocr_image_bytes(bare)) == (1, 72, 72)

    pdf = b"%PDF-1.4 fake"
    assert neutral_ocr_image_bytes(pdf) is pdf
    junk = b"not-an-image"
    assert neutral_ocr_image_bytes(junk) is junk


def test_removed_vision_keys_in_config_do_not_block_other_vision_settings(tmp_path):
    import importlib
    import json
    from types import SimpleNamespace
    from plugin.framework.config import reset_config_for_tests
    from plugin.vision.venv.vision_docling import DoclingPipelineParams, _apply_pipeline_params

    cfg_file = tmp_path / "writeragent.json"
    cfg_file.write_text(
        json.dumps(
            {
                "vision.insert_mode": "structured",
                "vision.rapidocr_detect_orientation": False,
                "vision.table_mode": "fast",
                "vision.do_cell_matching": False,
                "vision.device": "cpu",
                "vision.layout_model": "egret_large",
                "vision.create_orphan_clusters": False,
                "vision.do_formula_enrichment": False,
                "vision.do_code_enrichment": False,
                "vision.ocr_backend": "tesseract",
                "vision.quality": "accurate",
                "vision.text_score": 0.8,
                "vision.document_timeout": 120,
                "vision.delete_image_after_insert": True,
            }
        ),
        encoding="utf-8",
    )
    try:
        with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
            reset_config_for_tests()
            merged = merge_vision_params()
    finally:
        reset_config_for_tests()

    for removed in (
        "insert_mode",
        "rapidocr_detect_orientation",
        "table_mode",
        "do_cell_matching",
        "device",
        "layout_model",
        "create_orphan_clusters",
        "do_formula_enrichment",
        "do_code_enrichment",
    ):
        assert removed not in merged
    assert merged["ocr_backend"] == "tesseract"
    assert merged["quality"] == "accurate"
    assert merged["text_score"] == 0.8
    assert merged["document_timeout"] == 120
    assert merged["delete_image_after_insert"] is True

    pipeline_opts = MagicMock()
    pipeline_opts.table_structure_options = SimpleNamespace(mode=None, do_cell_matching=False)
    pipeline_opts.layout_options = SimpleNamespace(create_orphan_clusters=False, model_spec=None)
    fake_pipeline_mod = SimpleNamespace(
        TableFormerMode=SimpleNamespace(ACCURATE="accurate_mode"),
        AcceleratorOptions=MagicMock(),
    )
    fake_stage_mod = SimpleNamespace(
        OBJECT_DETECTION_LAYOUT_HERON=SimpleNamespace(model_spec="heron_spec"),
    )
    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == "docling.datamodel.pipeline_options":
            return fake_pipeline_mod
        if name == "docling.datamodel.stage_model_specs":
            return fake_stage_mod
        return real_import(name, *args, **kwargs)

    with patch("plugin.vision.venv.vision_docling.importlib.import_module", side_effect=fake_import):
        _apply_pipeline_params(pipeline_opts, DoclingPipelineParams.from_params(merged))

    assert pipeline_opts.do_formula_enrichment is True
    assert pipeline_opts.do_code_enrichment is True
    assert pipeline_opts.table_structure_options.do_cell_matching is True
    assert pipeline_opts.layout_options.create_orphan_clusters is True


def test_is_css_inline_import_error():
    exc = ImportError("No module named 'css_inline'")
    assert is_css_inline_import_error(exc) is True
    assert is_css_inline_import_error(ImportError("docling missing")) is False


def test_css_inline_unavailable_result():
    result = css_inline_unavailable_result("extract_text")
    assert result["status"] == "error"
    assert result["code"] == "CSS_INLINE_UNAVAILABLE"
    assert result["helper"] == "extract_text"


def test_merge_vision_params_logs_config_read_failure():
    # Config read failures are logged, and the template params still apply.
    with patch("plugin.framework.config.get_config", side_effect=Exception("config read failed")), patch(
        "plugin.vision.vision_common.log.exception"
    ) as mock_log:
        merged = merge_vision_params({"ocr_backend": "tesseract"})
        assert merged["ocr_backend"] == "tesseract"
        mock_log.assert_called_once()


def test_resolve_engine_valid_and_unknown():
    # Unknown engine names (e.g. "padle") must raise ValueError, not silently default to docling.
    assert resolve_engine({"engine": "docling"}) == "docling"
    assert resolve_engine({"engine": "paddle"}) == "paddle"
    with pytest.raises(ValueError, match="Unknown vision engine 'padle'"):
        resolve_engine({"engine": "padle"})


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, 0.0),
        ({"document_timeout": None}, 0.0),
        ({"document_timeout": "abc"}, 0.0),
        ({"document_timeout": float("nan")}, 0.0),
        ({"document_timeout": float("inf")}, 0.0),
        ({"document_timeout": -5}, 0.0),
        ({"document_timeout": "120"}, 120.0),
        ({"document_timeout": 240}, 240.0),
    ],
)
def test_docling_document_timeout_invalid_values_mean_no_limit(params, expected):
    assert docling_document_timeout(params) == expected


def test_table_to_tsv_lines_preserves_empty_cells():
    # table_to_tsv_lines must preserve empty cells so columns stay aligned.
    table = {
        "columns": ["Col1", "", "Col3"],
        "rows": [["A", "", "C"], ["D", "E", ""]],
    }
    lines = table_to_tsv_lines(table)
    assert lines == ["Col1\t\tCol3", "A\t\tC", "D\tE\t"]


class _Box:
    def __init__(self, l, t, r, b, coord_origin=""):  # noqa: E741
        self.l, self.t, self.r, self.b = l, t, r, b
        self.coord_origin = coord_origin


class _NumpyRow:
    """A 4-number box that is not a list/tuple, like a numpy rec_boxes row."""

    def __init__(self, values):
        self._values = values

    def __len__(self):
        return len(self._values)

    def __getitem__(self, index):
        return self._values[index]


def test_bbox_to_xywh_sequence_forms():
    quad = [[10, 10], [40, 10], [40, 20], [10, 20]]
    assert bbox_to_xywh(quad) == [10, 10, 30, 10]
    assert bbox_to_xywh([10, 10, 300, 200]) == [10, 10, 290, 190]
    assert bbox_to_xywh(_NumpyRow([10, 10, 300, 200])) == [10, 10, 290, 190]
    assert bbox_to_xywh([10, 10, 10, 20]) == [10, 10, 0, 10]
    assert bbox_to_xywh([]) == [0, 0, 0, 0]
    assert bbox_to_xywh(None) == [0, 0, 0, 0]
    assert bbox_to_xywh([[10, 10]]) == [10, 10, 0, 0]
    assert bbox_to_xywh([[10], [20]]) == [0, 0, 0, 0]


def test_bbox_to_xywh_dict_and_object_forms():
    assert bbox_to_xywh({"l": 10, "t": 10, "r": 50, "b": 30}) == [10, 10, 40, 20]
    assert bbox_to_xywh(_Box(10, 10, 50, 30)) == [10, 10, 40, 20]
    bottomleft = {"l": 10.0, "b": 20.0, "r": 50.0, "t": 60.0, "coord_origin": "BOTTOMLEFT"}
    assert bbox_to_xywh(bottomleft, page_height=100.0) == [10, 40, 40, 40]
    assert bbox_to_xywh(_Box(10.0, 60.0, 50.0, 20.0, "BOTTOMLEFT"), page_height=100.0) == [10, 40, 40, 40]
    assert bbox_to_xywh({"l": "bad", "t": 1, "r": 2, "b": 3}) == [0, 0, 0, 0]


def test_bbox_to_xywh_zero_height_coord_origin_enum():
    class _CoordOrigin(str, Enum):
        BOTTOMLEFT = "BOTTOMLEFT"

    enum_box = _Box(10.0, 700.0, 50.0, 700.0, _CoordOrigin.BOTTOMLEFT)
    str_box = _Box(10.0, 700.0, 50.0, 700.0, "BOTTOMLEFT")
    assert bbox_to_xywh(enum_box, page_height=800.0) == [10, 100, 40, 0]
    assert bbox_to_xywh(enum_box, page_height=800.0) == bbox_to_xywh(str_box, page_height=800.0)


def test_bbox_to_xywh_malformed_returns_zeros():
    # Malformed input returns [0, 0, 0, 0], as the docstring says.
    assert bbox_to_xywh([0, None, 5, 5]) == [0, 0, 0, 0]
    assert bbox_to_xywh([0, float("nan"), 5, 5]) == [0, 0, 0, 0]
    assert bbox_to_xywh([0, float("inf"), 5, 5]) == [0, 0, 0, 0]
    assert bbox_to_xywh(_NumpyRow([10, None, 30, 40])) == [0, 0, 0, 0]
    assert bbox_to_xywh([[float("nan"), 1], [2, 2], [3, 3], [4, 4]]) == [0, 0, 0, 0]
    assert bbox_to_xywh([[float("inf"), 1.0], [2.0, 2.0], [3.0, 3.0], [1.0, 4.0]]) == [0, 0, 0, 0]
    assert bbox_to_xywh({"l": float("nan"), "t": 10.0, "r": 20.0, "b": 30.0}) == [0, 0, 0, 0]
    assert bbox_to_xywh({"l": "nan", "t": 0, "r": 10, "b": 10}) == [0, 0, 0, 0]


def test_table_from_span_cells_falls_through_bad_alias():
    cells = [{"start_row_offset_idx": "bad", "start_row": 1, "start_col": 0, "text": "A"}]
    table = table_from_span_cells(cells, 2, 1, name="t")
    assert table["rows"] == [["A"]]


def test_table_from_span_cells_skips_dropped_rows_and_tracks_total():
    # Raising on .text pins that cells on dropped rows are never read before being skipped.
    class _DroppedCell:
        start_row_offset_idx = MAX_TABLE_ROWS + 1
        start_col_offset_idx = 0
        row_span = 1
        col_span = 1

        @property
        def text(self) -> str:
            raise AssertionError("dropped row cell should not be read")

    cells = [
        {"start_row_offset_idx": 0, "start_col_offset_idx": 0, "text": "Header"},
        {"start_row_offset_idx": MAX_TABLE_ROWS, "start_col_offset_idx": 0, "text": "LastKept"},
        _DroppedCell(),
    ]
    exact = table_from_span_cells(cells[:2], MAX_TABLE_ROWS + 1, 1, name="exact")
    assert exact is not None
    assert len(exact["rows"]) == MAX_TABLE_ROWS
    assert exact["rows"][-1] == ["LastKept"]
    assert exact["total_rows"] == MAX_TABLE_ROWS
    assert exact["truncated"] is False
    assert "hint" not in exact

    truncated = table_from_span_cells(cells, MAX_TABLE_ROWS + 5, 1, name="trunc")
    assert truncated is not None
    assert len(truncated["rows"]) == MAX_TABLE_ROWS
    assert truncated["rows"][-1] == ["LastKept"]
    assert truncated["total_rows"] == MAX_TABLE_ROWS + 4
    assert truncated["truncated"] is True
    assert "hint" in truncated


def test_root_exception_message_unwraps_cause_chain():
    root = ImportError("libGL.so.1: cannot open shared object file")
    mid = ImportError("cv2 import failed")
    mid.__cause__ = root
    outer = ImportError("paddleocr is not installed")
    outer.__cause__ = mid
    assert root_exception_message(outer) == "libGL.so.1: cannot open shared object file"


def test_merge_vision_params_reads_ocr_engine_settings():
    values = {
        "vision.ocr_backend": "tesseract",
        "vision.lang": "de",
        "vision.quality": "accurate",
        "vision.text_score": 0.75,
        "vision.document_timeout": 120,
    }
    with patch("plugin.framework.config.get_config", side_effect=lambda k: values.get(k)):
        merged = merge_vision_params(None)
        assert merged == {
            "ocr_backend": "tesseract",
            "quality": "accurate",
            "text_score": 0.75,
            "document_timeout": 120,
        }
        overridden = merge_vision_params({"rapidocr_model_size": "tiny"})
        assert overridden == {
            "ocr_backend": "tesseract",
            "quality": "accurate",
            "text_score": 0.75,
            "document_timeout": 120,
            "rapidocr_model_size": "tiny",
        }


def test_resolve_delete_image_after_insert():
    from plugin.vision.vision_common import VISION_CONFIG_KEYS, resolve_delete_image_after_insert

    assert "delete_image_after_insert" in VISION_CONFIG_KEYS
    with patch("plugin.framework.config.get_config", return_value=None):
        assert resolve_delete_image_after_insert(None) is False
        assert resolve_delete_image_after_insert({"delete_image_after_insert": True}) is True
        assert resolve_delete_image_after_insert({"delete_image_after_insert": "false"}) is False
        assert resolve_delete_image_after_insert({"delete_image_after_insert": ""}) is False
        assert resolve_delete_image_after_insert({"delete_image_after_insert": "none"}) is False
    with patch("plugin.framework.config.get_config", side_effect=lambda k: True if k == "vision.delete_image_after_insert" else None):
        assert resolve_delete_image_after_insert(None) is True
        assert resolve_delete_image_after_insert({"delete_image_after_insert": False}) is False


def test_vision_bool_strict_parsing():
    from plugin.vision.vision_common import fallback_engine_enabled, vision_bool

    for raw in ("1", "true", "YES", " on "):
        assert vision_bool(raw, False) is True
    for raw in ("0", "false", "NO", " off "):
        assert vision_bool(raw, True) is False
    for raw in ("", "none", "maybe", None):
        assert vision_bool(raw, False) is False
        assert vision_bool(raw, True) is True
    assert vision_bool(True, False) is True
    assert vision_bool(False, True) is False
    assert vision_bool(1, False) is True
    assert vision_bool(0, True) is False
    assert fallback_engine_enabled({"fallback_engine": ""}) is True
    assert fallback_engine_enabled({"fallback_engine": "none"}) is True


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2.144.0", True),
        ("2.145.0", False),
        ("2.151.1", False),
        ("unknown", False),
    ],
)
def test_docling_too_old(version: str, expected: bool):
    from plugin.vision.vision_common import docling_too_old

    assert docling_too_old(version) is expected


def test_ocr_backend_options_annotates_platforms():
    from plugin.vision.vision_common import OCR_BACKENDS, ocr_backend_options

    assert OCR_BACKENDS["ocrmac"].sys_platform == "darwin"
    assert OCR_BACKENDS["nemotron"].sys_platform == "linux"
    by_val = {o["value"]: o for o in ocr_backend_options()}
    assert by_val["ocrmac"]["platforms"] == ["darwin"]
    assert by_val["nemotron"]["platforms"] == ["linux"]


@pytest.mark.parametrize(
    ("platform", "saved", "expected_absent", "expected_present"),
    [
        ("linux", "rapidocr", {"ocrmac"}, {"nemotron"}),
        ("darwin", "rapidocr", {"nemotron"}, {"ocrmac"}),
        ("win32", "rapidocr", {"ocrmac", "nemotron"}, set()),
        ("linux", "ocrmac", set(), {"ocrmac", "nemotron"}),
    ],
)
def test_ocr_backend_options_filters_by_platform(platform: str, saved: str, expected_absent: set[str], expected_present: set[str]):
    import sys

    from plugin.chatbot.settings_fields import build_module_field_specs

    with (
        patch.object(sys, "platform", platform),
        patch("plugin.chatbot.settings_fields.get_config", side_effect=lambda k: saved if k == "vision.ocr_backend" else ""),
    ):
        specs = build_module_field_specs("vision", ctx=object(), control_ids="flat")
    backend_spec = next(s for s in specs if s["name"] == "ocr_backend")
    values = {o["value"] for o in backend_spec["options"]}
    assert not (values & expected_absent)
    assert expected_present <= values
