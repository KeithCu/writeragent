# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Vision / OCR dialog live preview job."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.calc.manipulator import not_editable_user_text
from plugin.chatbot.module_config_dialog import PreviewImage
from plugin.doc.compound_undo import undo_unavailable_error, undo_unavailable_user_text
from plugin.framework.errors import CalcError, DocumentDisposedError, ToolExecutionError
from plugin.framework.send_cancellation import SendCancellation, SendCancelled
from plugin.vision.vision_preview import render_preview_page, run_vision_insert, run_vision_preview
from plugin.tests.testing_utils import DisposedException


def test_preview_uses_first_selected_image_and_dialog_values():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    reports: list[str] = []
    expected = PreviewImage(MagicMock(), 1600, 2000, "Done: 5 characters.")

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Image2", MagicMock()), ("Image3", MagicMock())]),
        patch(
            "plugin.vision.vision_preview.run_trusted_vision",
            return_value={"status": "ok", "helper": "extract_structure", "html": "<p>hello</p>", "full_text": "hello"},
        ) as mock_run,
        patch("plugin.vision.vision_preview.render_preview_page", return_value=expected) as mock_render,
    ):
        out = run_vision_preview(ctx, {"quality": "accurate", "text_score": 0.7}, cancel, reports.append)

    assert out is expected
    assert mock_run.call_args.kwargs["helper"] == "extract_structure"
    assert mock_run.call_args.kwargs["params"] == {"quality": "accurate", "text_score": 0.7, "image_name": "Image2"}
    mock_render.assert_called_once_with(ctx, "<p>hello</p>", "Done: 5 characters.")


def test_preview_appends_language_fallback_note_to_summary():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    note = "OCR engine does not support ka-GE; used en instead."
    expected = PreviewImage(MagicMock(), 1600, 2000, f"Done: 5 characters. {note}")

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Image1", MagicMock())]),
        patch(
            "plugin.vision.vision_preview.run_trusted_vision",
            return_value={"status": "ok", "helper": "extract_structure", "html": "<p>hello</p>", "full_text": "hello", "message": note},
        ),
        patch("plugin.vision.vision_preview.render_preview_page", return_value=expected) as mock_render,
    ):
        out = run_vision_preview(ctx, {}, cancel, lambda _t: None)

    assert out is expected
    assert note in mock_render.call_args.args[2]


def test_preview_error_result_raises_tool_error():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Image1", MagicMock())]),
        patch(
            "plugin.vision.vision_preview.run_trusted_vision",
            return_value={"status": "error", "code": "DOCLING_UNAVAILABLE", "message": "Install docling"},
        ),
    ):
        with pytest.raises(ToolExecutionError, match="Install docling"):
            run_vision_preview(ctx, {}, cancel, lambda _t: None)


def test_load_models_hook_sends_exported_params_with_format():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    reports: list[str] = []
    expected = PreviewImage(MagicMock(), 1600, 2000, "Done: 2 characters.")

    def fake_run_trusted(_ctx, _doc, *, helper, params=None, cancel=None, on_exported=None, graphic=None):
        on_exported({"lang": "en", "quality": "accurate", "text_score": 0.7}, b"\x89PNG\r\n\x1a\n")
        return {"status": "ok", "helper": helper, "html": "<p>hi</p>", "full_text": "hi"}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Image1", MagicMock())]),
        patch("plugin.vision.vision_preview.run_trusted_vision", side_effect=fake_run_trusted),
        patch("plugin.vision.vision_preview.run_vision", return_value={"status": "ok"}) as mock_rpc,
        patch("plugin.vision.vision_preview.render_preview_page", return_value=expected),
    ):
        run_vision_preview(ctx, {}, cancel, reports.append)

    mock_rpc.assert_called_once()
    spec = mock_rpc.call_args.args[1]
    assert spec["helper"] == "load_models"
    assert spec["params"] == {"lang": "en", "quality": "accurate", "text_score": 0.7, "format": "image"}
    assert reports == ["Loading models…", "Recognizing text…", "Rendering preview…"]


def test_render_preview_page_closes_scratch_doc_on_failure():
    ctx = MagicMock()
    doc = MagicMock()
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda name: 29700 if name == "Height" else 21000
    doc.getStyleFamilies.return_value.getByName.return_value.getByName.return_value = style

    with (
        patch("plugin.vision.vision_preview.new_blank_writer", return_value=doc),
        patch("plugin.vision.vision_preview.insert_html_at_cursor", side_effect=RuntimeError("bad html")),
    ):
        with pytest.raises(RuntimeError, match="bad html"):
            render_preview_page(ctx, "<p>x</p>", "Done: 1 characters.")

    doc.close.assert_called_once_with(True)


def test_preview_with_delete_image_after_insert_never_inserts_or_deletes():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    expected = PreviewImage(MagicMock(), 1600, 2000, "Done: 5 characters.")

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Image1", MagicMock())]),
        patch(
            "plugin.vision.vision_preview.run_trusted_vision",
            return_value={"status": "ok", "helper": "extract_structure", "html": "<p>hello</p>", "full_text": "hello"},
        ),
        patch("plugin.vision.vision_preview.render_preview_page", return_value=expected),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as mock_insert,
        patch("plugin.doc.visual_helpers.delete_graphic") as mock_delete,
    ):
        out = run_vision_preview(ctx, {"delete_image_after_insert": True}, cancel, lambda _t: None)

    assert out is expected
    mock_insert.assert_not_called()
    mock_delete.assert_not_called()


def test_run_vision_insert_inserts_all_images_and_warms_models_once():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    reports: list[str] = []

    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>one</p>", "full_text": "one", "image_name": "Img1", "discovered_index": 0}
    res2 = {"status": "ok", "helper": "extract_structure", "html": "<p>two</p>", "full_text": "two", "image_name": "Img2", "discovered_index": 1}

    def fake_selection(c, d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        assert insert_into_document is False
        on_discovered([("Img1", None), ("Img2", None)])
        # run_trusted_vision strips image_name before invoking on_exported.
        on_exported(dict(params or {}), b"\x89PNG\r\n\x1a\n")
        on_exported(dict(params or {}), b"\x89PNG\r\n\x1a\n")
        return {
            "status": "ok",
            "images_processed": 2,
            "full_text": "one\n\ntwo",
            "individual_results": [res1, res2],
        }

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_preview.run_vision", return_value={"status": "ok"}) as mock_rpc,
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as mock_insert,
    ):
        summary = run_vision_insert(ctx, {"delete_image_after_insert": True, "quality": "fast"}, cancel, reports.append)

    assert summary == "Inserted 2 images."
    assert mock_rpc.call_count == 1
    assert reports == ["Loading models…", "Recognizing text…", "Recognizing text…", "Inserting…"]
    assert mock_insert.call_count == 2
    assert mock_insert.call_args_list[0].kwargs["params"] == {"delete_image_after_insert": True, "quality": "fast", "image_name": "Img1"}
    assert mock_insert.call_args_list[1].kwargs["params"] == {"delete_image_after_insert": True, "quality": "fast", "image_name": "Img2"}


def test_run_vision_insert_appends_language_fallback_note_to_summary():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    note = "OCR engine does not support ka-GE; used en instead."
    res1 = {
        "status": "ok",
        "helper": "extract_structure",
        "html": "<p>one</p>",
        "full_text": "one",
        "image_name": "Img1",
        "discovered_index": 0,
        "message": note,
    }

    def fake_selection(c, d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        on_discovered([("Img1", None)])
        return {"status": "ok", "images_processed": 1, "full_text": "one", "individual_results": [res1]}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)),
    ):
        summary = run_vision_insert(ctx, {}, cancel, lambda _t: None)

    assert note in summary


def test_run_vision_insert_fails_fast_on_draw():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=True),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection") as mock_sel,
    ):
        with pytest.raises(ToolExecutionError, match="use Preview for Draw/Impress"):
            run_vision_insert(ctx, {}, cancel, lambda _t: None)

    mock_sel.assert_not_called()


def test_run_vision_insert_cancelled_before_insert_skips_insert():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    call_idx = 0

    def main_call_cancels_on_insert(fn, *a, **kw):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            # Cancel right as the UI-thread insert closure is dispatched, after OCR returned ok.
            cancel.cancel()
        return fn(*a, **kw)

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=main_call_cancels_on_insert),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch(
            "plugin.vision.vision_preview.run_and_insert_vision_for_selection",
            return_value={
                "status": "ok",
                "images_processed": 1,
                "full_text": "hello",
                "individual_results": [{"status": "ok", "html": "<p>hello</p>", "full_text": "hello", "image_name": "Img1"}],
            },
        ),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as mock_insert,
    ):
        with pytest.raises(SendCancelled):
            run_vision_insert(ctx, {}, cancel, lambda _t: None)

    mock_insert.assert_not_called()


def test_run_vision_insert_cancelled_between_images_stops_after_first():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    call_idx = 0

    def main_call_cancels_before_second(fn, *a, **kw):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 3:
            # 1: _run_target, 2: insert Img1, 3: insert Img2 (cancelled before running).
            cancel.cancel()
        return fn(*a, **kw)

    res1 = {"status": "ok", "html": "<p>one</p>", "full_text": "one", "image_name": "Img1", "discovered_index": 0}
    res2 = {"status": "ok", "html": "<p>two</p>", "full_text": "two", "image_name": "Img2", "discovered_index": 1}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None), ("Img2", None)])
        return {
            "status": "ok",
            "images_processed": 2,
            "full_text": "one\n\ntwo",
            "individual_results": [res1, res2],
        }

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=main_call_cancels_before_second),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch(
            "plugin.vision.vision_preview.run_and_insert_vision_for_selection",
            side_effect=fake_selection,
        ),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as mock_insert,
    ):
        with pytest.raises(SendCancelled):
            run_vision_insert(ctx, {}, cancel, lambda _t: None)

    mock_insert.assert_called_once()
    assert mock_insert.call_args.kwargs["params"] == {"image_name": "Img1"}


def test_run_vision_insert_partial_failure_inserts_succeeded_and_raises():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>1</p>", "full_text": "1", "image_name": "Img1", "discovered_index": 0}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None)])
        return {
            "status": "error",
            "code": "VISION_ERROR",
            "message": "OCR failed for Img2 (boom); 1 of 2 images completed.",
            "individual_results": [res1],
        }

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch(
            "plugin.vision.vision_preview.run_and_insert_vision_for_selection",
            side_effect=fake_selection,
        ),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as mock_insert,
    ):
        with pytest.raises(ToolExecutionError, match="OCR failed for Img2"):
            run_vision_insert(ctx, {"delete_image_after_insert": False}, cancel, lambda _t: None)

    mock_insert.assert_called_once()
    assert mock_insert.call_args.kwargs["params"] == {"delete_image_after_insert": False, "image_name": "Img1"}


def test_run_vision_insert_total_error_never_inserts():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch(
            "plugin.vision.vision_preview.run_and_insert_vision_for_selection",
            return_value={"status": "error", "code": "VISION_ERROR", "message": "No text found.", "individual_results": []},
        ),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as mock_insert,
    ):
        with pytest.raises(ToolExecutionError, match="No text found."):
            run_vision_insert(ctx, {"delete_image_after_insert": True}, cancel, lambda _t: None)

    mock_insert.assert_not_called()


@pytest.mark.parametrize(
    "ocr_result",
    [
        {"status": "ok", "helper": "extract_structure", "html": "<h1>img</h1><p></p>", "full_text": "", "tables": []},
        {"status": "ok", "helper": "extract_structure", "html": "", "full_text": ""},
    ],
)
def test_preview_empty_ocr_reports_no_text_without_rendering(ocr_result):
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]),
        patch("plugin.vision.vision_preview.run_trusted_vision", return_value=ocr_result),
        patch("plugin.vision.vision_preview.render_preview_page") as mock_render,
    ):
        outcome = run_vision_preview(ctx, {}, cancel, lambda _t: None)

    assert outcome == "No text detected."
    mock_render.assert_not_called()


def test_run_vision_insert_empty_ocr_inserts_nothing():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    no_text = {"status": "ok", "helper": "extract_structure", "html": "<h1>img</h1><p></p>", "full_text": "", "tables": [], "image_name": "Img1", "discovered_index": 0}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None)])
        return {"status": "ok", "images_processed": 1, "full_text": "", "individual_results": [no_text]}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.framework.doc_type.is_writer", return_value=True),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.writer.html_insert.insert_html_at_cursor") as mock_html_insert,
        patch("plugin.vision.vision_egress.prepare_vision_writer_insert") as mock_prepare,
        patch("plugin.doc.visual_helpers.delete_graphic") as mock_delete,
    ):
        status = run_vision_insert(ctx, {"delete_image_after_insert": True}, cancel, lambda _t: None)

    assert status == "No text detected."
    mock_prepare.assert_not_called()
    mock_html_insert.assert_not_called()
    mock_delete.assert_not_called()


def test_run_vision_insert_reports_image_kept():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>abc</p>", "full_text": "abc", "image_name": "Img1", "discovered_index": 0}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None)])
        return {"status": "ok", "images_processed": 1, "full_text": "abc", "individual_results": [res1]}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("image_kept", False)),
    ):
        status = run_vision_insert(ctx, {"delete_image_after_insert": True}, cancel, lambda _t: None)

    assert status == "Inserted: 3 characters. Image kept because LibreOffice cannot record deleting it as a tracked change."


def test_run_vision_insert_reports_image_deleted():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>abc</p>", "full_text": "abc", "image_name": "Img1", "discovered_index": 0}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None)])
        return {"status": "ok", "images_processed": 1, "full_text": "abc", "individual_results": [res1]}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("image_deleted", False)),
    ):
        status = run_vision_insert(ctx, {"delete_image_after_insert": True}, cancel, lambda _t: None)

    assert status == "Inserted: 3 characters. Source images deleted: 1."


def test_run_vision_insert_partial_error_includes_deleted_note():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>abc</p>", "full_text": "abc", "image_name": "Img1", "discovered_index": 0}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None)])
        return {
            "status": "error",
            "code": "IMAGE_NOT_FOUND",
            "message": "OCR failed for Img2 (missing); 1 of 2 images completed.",
            "individual_results": [res1],
        }

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("image_deleted", False)),
    ):
        with pytest.raises(ToolExecutionError) as exc_info:
            run_vision_insert(ctx, {"delete_image_after_insert": True}, cancel, lambda _t: None)

    assert "Source images deleted: 1." in str(exc_info.value)


def test_run_vision_insert_counts_only_images_with_text():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>abc</p>", "full_text": "abc", "image_name": "Img1", "discovered_index": 0}
    res2 = {"status": "ok", "helper": "extract_structure", "html": "<p></p>", "full_text": "", "tables": [], "image_name": "Img2", "discovered_index": 1}

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Img1", None), ("Img2", None)])
        return {"status": "ok", "images_processed": 2, "full_text": "abc", "individual_results": [res1, res2]}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=[("inserted", False), ("empty", False)]),
    ):
        status = run_vision_insert(ctx, {}, cancel, lambda _t: None)

    assert status == "Inserted: 3 characters."


def test_preview_closed_document_raises_document_disposed():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Image1", MagicMock())]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.doc.visual_helpers.get_graphic_object_by_name", side_effect=DisposedException("SwXTextDocument not valid")),
        patch("plugin.vision.vision_runner.run_vision") as mock_run_vision,
    ):
        with pytest.raises(DocumentDisposedError):
            run_vision_preview(ctx, {}, cancel, lambda _t: None)

    mock_run_vision.assert_not_called()


def test_preview_exports_discovered_unnamed_shape_after_selection_changes():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    shape_a = MagicMock()
    shape_b = MagicMock()
    exported_objs: list[object] = []
    expected = PreviewImage(MagicMock(), 1600, 2000, "Done: 2 characters.")

    def fake_export(_ctx, obj, **_kwargs):
        exported_objs.append(obj)
        return b"\x89PNG\r\n\x1a\n"

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_runner.is_writer", return_value=False),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("", shape_a)]),
        patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape_b),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p: dict(p or {})),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=fake_export),
        patch("plugin.vision.vision_runner.get_lo_locale", return_value="en-US"),
        patch(
            "plugin.vision.vision_runner.run_vision",
            return_value={"status": "ok", "helper": "extract_structure", "html": "<p>hi</p>", "full_text": "hi"},
        ),
        patch("plugin.vision.vision_preview.render_preview_page", return_value=expected),
    ):
        out = run_vision_preview(ctx, {}, cancel, lambda _t: None)

    assert out is expected
    assert exported_objs == [shape_a]


def test_run_vision_insert_passes_discovered_unnamed_shape_to_insert():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    shape_a = MagicMock()
    inserted_graphics: list[object] = []

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("", shape_a)])
        return {
            "status": "ok",
            "images_processed": 1,
            "full_text": "hi",
            "individual_results": [{"status": "ok", "helper": "extract_structure", "html": "<p>hi</p>", "full_text": "hi", "image_name": "", "discovered_index": 0}],
        }

    def fake_insert(_ctx, _doc, _res, *, params=None, graphic=None):
        del params
        inserted_graphics.append(graphic)
        return "inserted", False

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert),
    ):
        status = run_vision_insert(ctx, {}, cancel, lambda _t: None)

    assert status == "Inserted: 2 characters."
    assert inserted_graphics == [shape_a]


def test_run_vision_insert_keeps_distinct_same_name_shapes():
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    shape_a = MagicMock()
    shape_b = MagicMock()
    inserted_graphics: list[object] = []

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Pic", shape_a), ("Pic", shape_b)])
        return {
            "status": "ok",
            "images_processed": 2,
            "full_text": "ab",
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<p>a</p>", "full_text": "a", "image_name": "Pic", "discovered_index": 0},
                {"status": "ok", "helper": "extract_structure", "html": "<p>b</p>", "full_text": "b", "image_name": "Pic", "discovered_index": 1},
            ],
        }

    def fake_insert(_ctx, _doc, _res, *, params=None, graphic=None):
        del params
        inserted_graphics.append(graphic)
        return "inserted", False

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert),
    ):
        status = run_vision_insert(ctx, {}, cancel, lambda _t: None)

    assert status == "Inserted 2 images."
    assert inserted_graphics == [shape_a, shape_b]


@pytest.mark.parametrize(
    ("error", "user_text"),
    [
        (undo_unavailable_error("this OCR insert"), undo_unavailable_user_text),
        (CalcError("agent text", code="CELLS_PROTECTED"), not_editable_user_text),
    ],
)
def test_run_vision_insert_refusal_on_insert_uses_user_message(error, user_text):
    ctx = MagicMock()
    doc = MagicMock()
    cancel = SendCancellation()
    res1 = {"status": "ok", "helper": "extract_structure", "html": "<p>1</p>", "full_text": "1", "image_name": "Img1", "discovered_index": 0}

    def fake_selection(_c, _d, *, on_discovered=None, **_kw):
        on_discovered([("Img1", None)])
        return {"status": "ok", "images_processed": 1, "full_text": "1", "individual_results": [res1]}

    with (
        patch("plugin.vision.vision_preview.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_preview.get_active_document", return_value=doc),
        patch("plugin.vision.vision_preview.supports_vision_manual", return_value=True),
        patch("plugin.vision.vision_preview.is_draw", return_value=False),
        patch("plugin.vision.vision_preview.run_and_insert_vision_for_selection", side_effect=fake_selection),
        patch(
            "plugin.vision.vision_egress.insert_vision_result",
            side_effect=error,
        ),
    ):
        with pytest.raises(ToolExecutionError) as exc_info:
            run_vision_insert(ctx, {}, cancel, lambda _t: None)

    assert exc_info.value.code == error.code
    assert str(exc_info.value) == user_text(error)
    assert "Do not repeat the call" not in str(exc_info.value)
