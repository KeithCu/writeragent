# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for LLM vision OCR tools and availability gating."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.service import ServiceRegistry
from plugin.framework.tool import ToolRegistry
from plugin.vision.vision_availability import (
    filter_unavailable_delegate_domains,
    filter_vision_specialized_tools,
)
from plugin.vision.vision_tools import ExtractStructureFromImage


@pytest.fixture
def writer_doc():
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    return doc


@pytest.fixture
def calc_doc():
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.sheet.SpreadsheetDocument"
    return doc


@pytest.fixture
def tool_ctx():
    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.ctx = MagicMock()
    ctx.doc_type = "writer"
    return ctx


def _registry_with_vision_tool() -> ToolRegistry:
    from tests.tool_registry_filters import append_production_tool_registry_filters

    services = ServiceRegistry()
    registry = ToolRegistry(services)
    registry.register(ExtractStructureFromImage())
    append_production_tool_registry_filters(registry)
    return registry


def test_extract_structure_not_in_default_core_list(writer_doc):
    registry = _registry_with_vision_tool()
    names = {t.name for t in registry.get_tools(doc=writer_doc)}
    assert "image_extract_structure" not in names
    assert "extract_text_from_image" not in names


@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=True)
def test_extract_structure_in_vision_domain(_mock_avail, writer_doc, calc_doc):
    registry = _registry_with_vision_tool()
    uno_ctx = MagicMock()
    for doc in (writer_doc, calc_doc):
        names = {
            t.name
            for t in registry.get_tools(doc=doc, active_domain="vision", exclude_tiers=(), ctx=uno_ctx)
        }
        assert "image_extract_structure" in names
        assert "extract_text_from_image" not in names


@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=False)
def test_extract_structure_hidden_when_vision_unavailable(_mock_avail, writer_doc):
    registry = _registry_with_vision_tool()
    uno_ctx = MagicMock()
    names = {
        t.name
        for t in registry.get_tools(doc=writer_doc, active_domain="vision", exclude_tiers=(), ctx=uno_ctx)
    }
    assert "image_extract_structure" not in names


@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=True)
def test_delegate_writer_gateway_includes_vision(_mock_avail):
    from plugin.doc.specialized_base import DelegateToSubagent

    gateway = DelegateToSubagent()
    domains = (gateway.get_parameters() or {})["properties"]["domain"]["enum"]
    assert "vision" in domains


@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=False)
def test_delegate_schema_hides_vision_when_unavailable(_mock_avail):
    schema = {
        "type": "function",
        "function": {
            "name": "delegate_to_subagent",
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "enum": ["images", "vision", "bookmarks"]},
                },
            },
        },
    }
    filtered = filter_unavailable_delegate_domains([schema])
    enum = filtered[0]["function"]["parameters"]["properties"]["domain"]["enum"]
    assert "vision" not in enum
    assert "images" in enum


def test_filter_vision_specialized_tools_removes_tool():
    tool = ExtractStructureFromImage()
    other = MagicMock()
    other.name = "workflow_finished"
    with patch("plugin.vision.vision_availability.vision_venv_configured", return_value=False):
        filtered = filter_vision_specialized_tools([tool, other])
    assert tool not in filtered
    assert other in filtered


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_happy_path_inserts(
    mock_run,
    mock_main_thread,
    tool_ctx,
):
    mock_run.return_value = {
        "status": "ok",
        "helper": "extract_structure",
        "full_text": "Hello scan",
        "html": "<p>Hello scan</p>",
        "metrics": {"line_count": 1},
        "warnings": [],
        "inserted": True,
        "images_processed": 1,
        "message": "OCR complete.",
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    tool = ExtractStructureFromImage()
    result = tool.execute(tool_ctx, insert_into_document=True)

    assert result["status"] == "ok"
    assert result["helper"] == "extract_structure"
    assert result["full_text"] == "Hello scan"
    assert result["inserted"] is True
    assert "tracked" not in result
    assert "recorded" not in result
    mock_run.assert_called_once()
    assert mock_run.call_args.kwargs["helper"] == "extract_structure"
    assert mock_run.call_args.kwargs["insert_into_document"] is True


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_return_only_skips_insert(
    mock_run,
    mock_main_thread,
    tool_ctx,
):
    mock_run.return_value = {
        "status": "ok",
        "helper": "extract_structure",
        "full_text": "text only",
        "html": "<p>text only</p>",
        "metrics": {},
        "warnings": [],
        "inserted": False,
        "images_processed": 1,
        "message": "OCR complete (text returned only; not inserted).",
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    tool = ExtractStructureFromImage()
    result = tool.execute(tool_ctx, insert_into_document=False)

    assert result["status"] == "ok"
    assert result["inserted"] is False
    assert mock_run.call_args.kwargs["insert_into_document"] is False


def test_extract_structure_rejects_unsupported_doc(tool_ctx):
    tool_ctx.doc_type = "notebook"
    tool = ExtractStructureFromImage()
    result = tool.execute(tool_ctx)
    assert result["status"] == "error"
    assert "Draw" in result.get("message", "")


@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_draw_omitted_insert_is_return_only(mock_run, tool_ctx):
    mock_run.return_value = {"status": "ok", "full_text": "scan", "inserted": False}
    tool = ExtractStructureFromImage()
    for doc_type in ("draw", "impress"):
        tool_ctx.doc_type = doc_type
        result = tool.execute(tool_ctx)
        assert result["status"] == "ok"
        assert mock_run.call_args.kwargs["insert_into_document"] is False


@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_draw_true_is_vision_error(mock_run, tool_ctx):
    tool_ctx.doc_type = "draw"
    result = ExtractStructureFromImage().execute(tool_ctx, insert_into_document=True)
    assert result["status"] == "error"
    assert result.get("code") == "VISION_ERROR"
    mock_run.assert_not_called()


@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=True)
@patch.object(ExtractStructureFromImage, "execute", return_value={"status": "ok"})
def test_delegate_draw_vision_passes_insert_false(mock_execute, _avail):
    from plugin.doc.specialized_base import DelegateToSubagent

    ctx = MagicMock()
    ctx.ctx = MagicMock()
    ctx.doc_type = "draw"
    out = DelegateToSubagent().execute(ctx, domain="vision", task="")
    assert out["status"] == "ok"
    mock_execute.assert_called_once()
    assert mock_execute.call_args.kwargs["insert_into_document"] is False


@patch("plugin.chatbot.smol_agent.run_inner_tool_agent")
@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=True)
@patch.object(ExtractStructureFromImage, "execute", return_value={"status": "ok", "full_text": "hi"})
def test_delegate_vision_runs_ocr_directly(mock_execute, _avail, mock_run_agent):
    from plugin.doc.specialized_base import DelegateToSubagent

    ctx = MagicMock()
    ctx.ctx = MagicMock()
    ctx.doc_type = "writer"
    gateway = DelegateToSubagent()
    result = gateway.execute(
        ctx,
        domain="vision",
        task="return the recognized text as plain Unicode",
    )

    assert result["status"] == "ok"
    mock_execute.assert_called_once()
    assert mock_execute.call_args.kwargs["insert_into_document"] is True
    mock_run_agent.assert_not_called()


@patch("plugin.chatbot.smol_agent.run_inner_tool_agent")
@patch("plugin.vision.vision_availability.vision_venv_configured", return_value=False)
def test_delegate_vision_unavailable_skips_sub_agent(_avail, mock_run_agent):
    from plugin.doc.specialized_base import DelegateToSubagent

    ctx = MagicMock()
    ctx.ctx = MagicMock()
    gateway = DelegateToSubagent()
    result = gateway.execute(ctx, domain="vision", task="OCR image")

    assert result["status"] == "error"
    assert result.get("code") == "VISION_UNAVAILABLE"
    mock_run_agent.assert_not_called()


def test_delegate_vision_requires_document_lock_when_sub_agent():
    from plugin.doc.specialized_base import DelegateToSubagent

    gateway = DelegateToSubagent()
    assert gateway.requires_document_lock({"domain": "vision"}) is True


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_partial_failure_details(mock_run, mock_main_thread, tool_ctx):
    mock_run.return_value = {
        "status": "error",
        "code": "VISION_ERROR",
        "helper": "extract_structure",
        "message": "boom",
        "partial": True,
        "inserted": True,
        "images_processed": 1,
        "image_names": ["Img1"],
        "failed_image": "Img2",
        "failed_images": ["Img2"],
        "deleted_images": ["Img1"],
        "kept_images_delete_not_trackable": ["Img3"],
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    result = ExtractStructureFromImage().execute(tool_ctx)
    assert result["status"] == "error"
    assert result["code"] == "VISION_ERROR"
    assert result["details"]["partial"] is True
    assert result["details"]["failed_image"] == "Img2"
    assert result["details"]["failed_images"] == ["Img2"]
    assert result["details"]["images_processed"] == 1
    assert result["details"]["image_names"] == ["Img1"]
    assert result["details"]["inserted"] is True
    assert result["details"]["deleted_images"] == ["Img1"]
    assert result["details"]["kept_images_delete_not_trackable"] == ["Img3"]


def test_extract_structure_reraises_document_disposed(tool_ctx):
    from plugin.framework.errors import DocumentDisposedError

    with patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection", side_effect=DocumentDisposedError("gone", object_type="vision")):
        with pytest.raises(DocumentDisposedError):
            ExtractStructureFromImage().execute(tool_ctx)


@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_preserves_zero_images_processed(mock_run, tool_ctx):
    mock_run.return_value = {
        "status": "ok",
        "helper": "extract_structure",
        "full_text": "",
        "images_processed": 0,
        "inserted": False,
        "message": "None found",
    }
    result = ExtractStructureFromImage().execute(tool_ctx)
    assert result["status"] == "ok"
    assert result["images_processed"] == 0


@pytest.mark.parametrize(
    ("raw_val", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
    ],
)
@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_coerces_insert_into_document(mock_run, tool_ctx, raw_val, expected):
    mock_run.return_value = {"status": "ok", "images_processed": 1}
    ExtractStructureFromImage().execute(tool_ctx, insert_into_document=raw_val)
    assert mock_run.call_args.kwargs["insert_into_document"] is expected


@pytest.mark.parametrize("mode", ["off", "record"])
@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_recorded_insert_is_flagged_tracked(mock_run, tool_ctx, mode):
    mock_run.return_value = {
        "status": "ok",
        "helper": "extract_structure",
        "full_text": "Hello scan",
        "html": "<p>Hello scan</p>",
        "metrics": {"line_count": 1},
        "warnings": [],
        "inserted": True,
        "images_processed": 1,
        "message": "OCR complete.",
        "recorded": True,
    }
    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode):
        result = ExtractStructureFromImage().execute(tool_ctx, insert_into_document=True)

    assert result["status"] == "ok"
    assert result["tracked"] is True
    assert result["pending_review"] is True
    assert "recorded" not in result
    if mode == "off":
        assert "review_mode" not in result
    else:
        assert result["review_mode"] == "record"


@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection")
def test_extract_structure_partial_error_after_recorded_insert_flags_tracked(mock_run, tool_ctx):
    mock_run.return_value = {
        "status": "error",
        "code": "VISION_ERROR",
        "helper": "extract_structure",
        "message": "OCR failed for Img2 (boom); 1 of 2 images completed.",
        "partial": True,
        "inserted": True,
        "images_processed": 1,
        "image_names": ["Img1"],
        "failed_image": "Img2",
        "failed_images": ["Img2"],
        "recorded": True,
    }
    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"):
        result = ExtractStructureFromImage().execute(tool_ctx, insert_into_document=True)

    assert result["status"] == "error"
    assert result["code"] == "VISION_ERROR"
    assert result["tracked"] is True
    assert result["pending_review"] is True
    assert "Applied as a tracked change pending the user's review" in result["message"]
    assert "recorded" not in result["details"]["vision_result"]
    assert result["details"]["failed_images"] == ["Img2"]


@patch("plugin.vision.vision_tools.run_and_insert_vision_for_selection", side_effect=RuntimeError("unexpected boom"))
def test_extract_structure_unexpected_error_logs_exception(_mock_run, tool_ctx, caplog):
    with caplog.at_level("ERROR", logger="plugin.vision.vision_tools"):
        result = ExtractStructureFromImage().execute(tool_ctx)

    assert result["status"] == "error"
    assert result["code"] == "VISION_ERROR"
    assert "unexpected boom" in result["message"]
    assert any(rec.exc_info is not None and "Vision OCR failed" in rec.message for rec in caplog.records)
