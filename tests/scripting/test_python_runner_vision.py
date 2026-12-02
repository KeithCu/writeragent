# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Run Python Script vision venv path."""

from __future__ import annotations

import builtins
from unittest.mock import MagicMock, patch

import pytest

from tests.scripting.python_runner_test_support import execute_and_insert_result
from plugin.framework.errors import user_stopped_payload
from plugin.framework.send_cancellation import SendCancellation
from plugin.scripting import python_runner as pr
from plugin.vision.vision_templates import get_vision_script_templates


def _vision_params_for(helper: str) -> dict:
    from plugin.scripting.helper_domain import ScriptFacts

    call_spec = ScriptFacts.from_source(get_vision_script_templates()[helper]).first_run_spec("run_vision") or {}
    return call_spec.get("params") if isinstance(call_spec.get("params"), dict) else {}


_EXTRACT_TEXT_RES = {
    "status": "ok",
    "helper": "extract_text",
    "html": "<p>line1</p><p>line2</p>",
    "metrics": {"line_count": 2},
}
_EXTRACT_STRUCTURE_WRITER_RES = {
    "status": "ok",
    "helper": "extract_structure",
    "html": "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>",
    "metrics": {"block_count": 2, "table_count": 1},
    "tables": [{"name": "table_1", "columns": ["A", "B"], "rows": [["1", "2"]]}],
    "blocks": [],
    "warnings": [],
}
_EXTRACT_STRUCTURE_CALC_RES = {
    "status": "ok",
    "helper": "extract_structure",
    "html": "<table><tr><td>1</td></tr></table>",
    "metrics": {"block_count": 0, "table_count": 1},
    "tables": [{"name": "table_1", "columns": ["A"], "rows": [["1"]]}],
    "blocks": [],
    "warnings": [],
}


@pytest.mark.parametrize(
    ("helper", "is_writer_doc", "individual_result", "check_image_none"),
    [
        ("extract_text", True, _EXTRACT_TEXT_RES, False),
        ("extract_text", False, _EXTRACT_TEXT_RES, False),
        ("extract_structure", True, _EXTRACT_STRUCTURE_WRITER_RES, False),
        ("extract_structure", False, _EXTRACT_STRUCTURE_CALC_RES, True),
    ],
    ids=["extract_text_writer", "extract_text_calc", "extract_structure_writer", "extract_structure_calc"],
)
@patch("plugin.vision.vision_egress.insert_vision_result")
@patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection")
def test_execute_and_insert_vision_venv_path(
    mock_orchestrator,
    mock_insert,
    helper,
    is_writer_doc,
    individual_result,
    check_image_none,
):
    ctx = MagicMock()
    doc = MagicMock()

    with patch("plugin.scripting.python_runner.is_writer", return_value=is_writer_doc), patch(
        "plugin.scripting.python_runner.is_calc", return_value=not is_writer_doc
    ), patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True):
        def _fake_orchestrator(*_a, on_discovered=None, **_kw):
            if on_discovered is not None:
                on_discovered([(individual_result.get("image_name", ""), None)])
            return {
                "status": "ok",
                "images_processed": 1,
                "helper": helper,
                "individual_results": [{**individual_result, "discovered_index": 0}],
            }

        mock_orchestrator.side_effect = _fake_orchestrator
        code = get_vision_script_templates()[helper]
        outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is True
    assert helper in outcome["status_ok_text"]
    if is_writer_doc:
        assert "HTML" in outcome["status_ok_text"]
    mock_orchestrator.assert_called_once()
    mock_insert.assert_called_once()
    params = mock_insert.call_args.kwargs["params"]
    assert params is not None
    if check_image_none:
        assert params.get("image_name") is None


@patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection")
def test_execute_and_insert_vision_forwards_image_name(mock_orchestrator):
    ctx = MagicMock()
    doc = MagicMock()

    with patch("plugin.scripting.python_runner.is_writer", return_value=True), patch(
        "plugin.scripting.python_runner.supports_vision_manual", return_value=True
    ), patch("plugin.scripting.python_runner.run_code_in_user_venv", return_value={"status": "ok", "result": None}), patch(
        "plugin.vision.vision_egress.insert_vision_result"
    ):
        def _fake_orchestrator(*_a, on_discovered=None, **_kw):
            if on_discovered is not None:
                on_discovered([("Photo1", None)])
            return {
                "status": "ok",
                "images_processed": 1,
                "helper": "extract_text",
                "individual_results": [{"status": "ok", "helper": "extract_text", "html": "<p>line1</p>", "metrics": {"line_count": 1}, "discovered_index": 0}],
            }

        mock_orchestrator.side_effect = _fake_orchestrator
        code = (
            'from writeragent.vision import run_vision\n'
            'result = run_vision({"helper": "extract_text", "params": {"image_name": "Photo1"}}, image, {})\n'
        )
        outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is True
    mock_orchestrator.assert_called_once()
    assert mock_orchestrator.call_args.kwargs["params"]["image_name"] == "Photo1"


@patch("plugin.scripting.python_runner.run_code_in_user_venv")
def test_execute_and_insert_vision_rejects_unsupported_doc(mock_venv):
    ctx = MagicMock()
    doc = MagicMock()
    code = get_vision_script_templates()["extract_text"]

    with patch("plugin.scripting.python_runner.supports_vision_manual", return_value=False):
        outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is False
    assert "Draw" in outcome["message"]
    assert "(took" not in outcome["message"]
    mock_venv.assert_not_called()


def test_execute_and_insert_vision_surfaces_no_image_selected():
    ctx = MagicMock()
    doc = MagicMock()
    code = get_vision_script_templates()["extract_text"]

    with patch("plugin.scripting.python_runner.is_writer", return_value=True), patch(
        "plugin.scripting.python_runner.supports_vision_manual", return_value=True
    ), patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[]):
        outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is False
    assert "embedded image" in outcome["message"]


def _import_without_prompts(name, globals=None, locals=None, fromlist=(), level=0):
    """Block ``plugin.framework.prompts`` to simulate a LibrePy install."""
    if name == "plugin.framework.prompts" or name.startswith("plugin.framework.prompts."):
        raise ImportError(f"No module named {name!r}")
    if fromlist:
        for item in fromlist:
            full = f"{name}.{item}" if name else item
            if full == "plugin.framework.prompts" or full.startswith("plugin.framework.prompts."):
                raise ImportError(f"No module named {full!r}")
    return _REAL_IMPORT(name, globals, locals, fromlist, level)


_REAL_IMPORT = builtins.__import__


@patch("plugin.vision.vision_egress.insert_vision_result")
@patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection")
def test_execute_and_insert_vision_venv_path_without_prompts_module(mock_orchestrator, mock_insert):
    """Run Python Script vision path must not require framework.prompts (LibrePy)."""
    ctx = MagicMock()
    doc = MagicMock()

    with patch("builtins.__import__", side_effect=_import_without_prompts):
        with patch("plugin.scripting.python_runner.is_writer", return_value=True), patch(
            "plugin.scripting.python_runner.is_calc", return_value=False
        ), patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True):
            def _fake_orchestrator(*_a, on_discovered=None, **_kw):
                if on_discovered is not None:
                    on_discovered([("", None)])
                return {
                    "status": "ok",
                    "images_processed": 1,
                    "helper": "extract_text",
                    "individual_results": [{"status": "ok", "helper": "extract_text", "html": "<p>line1</p>", "metrics": {"line_count": 1}, "discovered_index": 0}],
                }

            mock_orchestrator.side_effect = _fake_orchestrator
            code = get_vision_script_templates()["extract_text"]
            outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is True
    mock_orchestrator.assert_called_once()


@patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection")
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection")
def test_execute_and_insert_vision_multi_image_host_loop(mock_pairs, mock_orchestrator):
    ctx = MagicMock()
    doc = MagicMock()
    mock_pairs.return_value = [("A", MagicMock()), ("B", MagicMock())]
    mock_orchestrator.return_value = {
        "status": "ok",
        "helper": "extract_text",
        "full_text": "a\n\nb",
        "images_processed": 2,
        "inserted": True,
    }
    code = get_vision_script_templates()["extract_text"]

    with patch("plugin.scripting.python_runner.is_writer", return_value=True), patch(
        "plugin.scripting.python_runner.is_calc", return_value=False
    ), patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True), patch(
        "plugin.scripting.python_runner.run_code_in_user_venv"
    ), patch(
        "plugin.scripting.client.run_vision"
    ) as mock_run_vision:
        mock_run_vision.return_value = {
            "status": "ok",
            "html": "<p>mock</p>",
            "full_text": "mock",
            "context": {"image_name": "A"}
        }

        with patch("plugin.vision.vision_egress.insert_vision_result"):
            outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is True
    assert "2 images" in outcome["status_ok_text"]
    mock_orchestrator.assert_called_once()
    mock_run_vision.assert_not_called()


@patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection")
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection")
def test_execute_and_insert_vision_single_image_in_text_range_uses_host_loop(mock_pairs, mock_orchestrator):
    """Text range with one image: selection export fails; host orchestrator must run."""
    ctx = MagicMock()
    doc = MagicMock()
    mock_pairs.return_value = [("OnlyImg", MagicMock())]
    def _fake_orchestrator(*_a, on_discovered=None, **_kw):
        if on_discovered is not None:
            on_discovered([("OnlyImg", None)])
        return {
            "status": "ok",
            "helper": "extract_text",
            "full_text": "one",
            "images_processed": 1,
            "inserted": True,
            "individual_results": [{"status": "ok", "helper": "extract_text", "html": "<p>mock</p>", "full_text": "one", "image_name": "OnlyImg", "discovered_index": 0}],
        }

    mock_orchestrator.side_effect = _fake_orchestrator
    code = get_vision_script_templates()["extract_text"]

    with patch("plugin.scripting.python_runner.is_writer", return_value=True), patch(
        "plugin.scripting.python_runner.is_calc", return_value=False
    ), patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True), patch(
        "plugin.scripting.python_runner.run_code_in_user_venv"
    ), patch(
        "plugin.scripting.client.run_vision"
    ) as mock_run_vision:
        mock_run_vision.return_value = {
            "status": "ok",
            "html": "<p>mock</p>",
            "full_text": "mock",
            "context": {"image_name": "OnlyImg"}
        }

        with patch("plugin.vision.vision_egress.insert_vision_result"):
            outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is True
    assert "Inserted formatted HTML" in outcome["status_ok_text"]
    assert "2 images" not in outcome["status_ok_text"]
    mock_orchestrator.assert_called_once()
    mock_run_vision.assert_not_called()


def test_execute_and_insert_vision_partial_failure_inserts_completed_results():
    """Bug 1: When image N fails in a multi-image run, images 1..N-1 are inserted before error is returned."""
    ctx = MagicMock()
    doc = MagicMock()
    code = get_vision_script_templates()["extract_text"]

    def _fake_partial(*_a, on_discovered=None, **_kw):
        if on_discovered is not None:
            on_discovered([("Img1", None)])
        return partial_error

    partial_error = {
        "status": "error",
        "message": "Image 2 OCR failed",
        "failed_image": "Img2",
        "images_processed": 1,
        "partial": True,
        "inserted": False,
        "individual_results": [
            {
                "status": "ok",
                "helper": "extract_text",
                "html": "<p>Image 1 text</p>",
                "image_name": "Img1",
                "discovered_index": 0,
                "context": {"image_name": "Img1"},
            }
        ],
    }

    with (
        patch("plugin.scripting.python_runner.is_writer", return_value=True),
        patch("plugin.scripting.python_runner.is_calc", return_value=False),
        patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True),
        patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", side_effect=_fake_partial),
        patch("plugin.vision.vision_egress.insert_vision_result") as mock_insert,
    ):
        outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is False
    assert "Image 2 OCR failed" in outcome["message"]
    # Image 1 result must have been inserted before returning the error
    mock_insert.assert_called_once()
    assert mock_insert.call_args.args[2]["image_name"] == "Img1"


def test_prepare_rps_execution_vision_runs_before_calc_data():
    """Bug 2: Vision branch runs before Calc py_data resolution to avoid erroring on graphic selections."""
    ctx = MagicMock()
    doc = MagicMock()
    code = get_vision_script_templates()["extract_text"]

    with (
        patch("plugin.scripting.python_runner.is_calc", return_value=True),
        patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True),
        patch("plugin.scripting.python_runner.resolve_python_data", side_effect=RuntimeError("selection is not a range")) as mock_calc_data,
        patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", return_value={"status": "ok", "individual_results": []}),
    ):
        from plugin.scripting.python_runner import _prepare_rps_execution

        prepared = _prepare_rps_execution(ctx, doc, code)

    assert isinstance(prepared, pr.PreparedVision)
    # Calc data resolution must not have run for vision scripts
    mock_calc_data.assert_not_called()


def test_execute_and_insert_vision_inserts_each_individual_result():
    ctx = MagicMock()
    doc = MagicMock()
    code = get_vision_script_templates()["extract_structure"]
    def _fake_payload(*_a, on_discovered=None, **_kw):
        if on_discovered is not None:
            on_discovered([("A", None), ("B", None)])
        return mock_payload

    mock_payload = {
        "status": "ok",
        "images_processed": 2,
        "helper": "extract_structure",
        "html": "",
        "individual_results": [
            {
                "helper": "extract_structure",
                "html": "<p>A</p>",
                "image_name": "A",
                "discovered_index": 0,
                "tables": [{"name": "t1"}],
            },
            {
                "helper": "extract_structure",
                "html": "<p>B</p>",
                "image_name": "B",
                "discovered_index": 1,
            },
        ],
    }

    with (
        patch("plugin.scripting.python_runner.is_writer", return_value=True),
        patch("plugin.scripting.python_runner.is_calc", return_value=False),
        patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True),
        patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", side_effect=_fake_payload),
        patch("plugin.vision.vision_egress.insert_vision_result") as mock_insert,
    ):
        outcome = execute_and_insert_result(ctx, doc, code)

    assert outcome["ok"] is True
    assert mock_insert.call_count == 2
    first_call_dict = mock_insert.call_args_list[0].args[2]
    second_call_dict = mock_insert.call_args_list[1].args[2]
    assert first_call_dict["tables"] == [{"name": "t1"}]
    assert first_call_dict["image_name"] == "A"
    assert second_call_dict["image_name"] == "B"
    assert "images_processed" not in first_call_dict
    assert "images_processed" not in second_call_dict


def test_rps_finish_vision_skips_insert_on_draw():
    from plugin.scripting.python_runner import _finish_vision_execution

    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    response = {
        "vision_selection_result": {
            "status": "ok",
            "images_processed": 1,
            "individual_results": [{"status": "ok", "helper": "extract_structure", "html": "<p>x</p>"}],
        },
        "vision_graphics": [],
    }
    with patch("plugin.scripting.python_runner.is_draw", return_value=True), patch(
        "plugin.vision.vision_egress.insert_vision_result"
    ) as mock_insert:
        out = _finish_vision_execution(prepared, response)
    assert out["ok"] is True
    assert "not inserted" in out["status_ok_text"].lower()
    mock_insert.assert_not_called()


def test_execute_and_insert_vision_does_not_read_results_key():
    ctx = MagicMock()
    doc = MagicMock()
    code = get_vision_script_templates()["extract_text"]
    mock_payload = {
        "status": "ok",
        "images_processed": 2,
        "helper": "extract_text",
        "results": [{"html": "<p>1</p>"}, {"html": "<p>2</p>"}],
    }

    with (
        patch("plugin.scripting.python_runner.is_writer", return_value=True),
        patch("plugin.scripting.python_runner.is_calc", return_value=False),
        patch("plugin.scripting.python_runner.supports_vision_manual", return_value=True),
        patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", return_value=mock_payload),
        patch("plugin.vision.vision_egress.insert_vision_result") as mock_insert,
    ):
        outcome = execute_and_insert_result(ctx, doc, code)

    mock_insert.assert_not_called()
    assert outcome["ok"] is True
    assert "2 images" in outcome["status_ok_text"]


def test_rps_finish_vision_all_empty_reports_no_text():
    from plugin.scripting.python_runner import _finish_vision_execution

    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    response = {
        "vision_selection_result": {
            "status": "ok",
            "images_processed": 1,
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<h1>img</h1><p></p>", "full_text": "", "tables": [], "image_name": "Img1", "discovered_index": 0}
            ],
        },
        "vision_graphics": [("Img1", None)],
    }
    with patch("plugin.scripting.python_runner.is_draw", return_value=False):
        out = _finish_vision_execution(prepared, response)
    assert out["ok"] is True
    assert "No text detected." in out["status_ok_text"]


def test_rps_finish_vision_draw_blank_image_reports_no_text():
    from plugin.scripting.python_runner import _finish_vision_execution

    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    response = {
        "vision_selection_result": {
            "status": "ok",
            "images_processed": 1,
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<h1>img</h1><p></p>", "full_text": "", "tables": [], "image_name": "Img1", "discovered_index": 0}
            ],
        },
        "vision_graphics": [("Img1", None)],
    }
    with patch("plugin.scripting.python_runner.is_draw", return_value=True):
        out = _finish_vision_execution(prepared, response)
    assert out["ok"] is True
    assert "No text detected." in out["status_ok_text"]


@pytest.mark.parametrize(
    ("outcome", "expected_note"),
    [
        ("image_deleted", "Source images deleted: 1."),
        ("image_kept", "Image kept because LibreOffice cannot record deleting it as a tracked change."),
    ],
)
def test_rps_finish_vision_includes_source_image_note(outcome, expected_note):
    from plugin.scripting.python_runner import _finish_vision_execution

    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    response = {
        "vision_selection_result": {
            "status": "ok",
            "images_processed": 1,
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<p>hi</p>", "full_text": "hi", "image_name": "Img1", "discovered_index": 0}
            ],
        },
        "vision_graphics": [("Img1", None)],
    }
    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=(outcome, False)),
    ):
        out = _finish_vision_execution(prepared, response)
    assert out["ok"] is True
    assert expected_note in out["status_ok_text"]


def test_rps_finish_vision_partial_error_includes_deleted_note():
    from plugin.scripting.python_runner import _finish_vision_execution

    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    response = {
        "vision_selection_result": {
            "status": "error",
            "message": "OCR failed for Img2 (boom); 1 of 2 images completed.",
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<p>hi</p>", "full_text": "hi", "image_name": "Img1", "discovered_index": 0}
            ],
        },
        "vision_graphics": [("Img1", None)],
    }
    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("image_deleted", False)),
    ):
        out = _finish_vision_execution(prepared, response)
    assert out["ok"] is False
    assert "Source images deleted: 1." in out["message"]


def test_rps_prepared_and_finish_passes_discovered_unnamed_shape():
    from plugin.scripting.python_runner import _finish_vision_execution, _run_prepared_rps

    shape_a = MagicMock()
    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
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

    with patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", side_effect=fake_selection):
        response = _run_prepared_rps(prepared)

    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert),
    ):
        out = _finish_vision_execution(prepared, response)

    assert out["ok"] is True
    assert inserted_graphics == [shape_a]


def test_rps_prepared_and_finish_keeps_distinct_same_name_shapes():
    from plugin.scripting.python_runner import _finish_vision_execution, _run_prepared_rps

    shape_a = MagicMock()
    shape_b = MagicMock()
    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    inserted_graphics: list[object] = []

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, cancel, on_exported
        on_discovered([("Pic", shape_a), ("Pic", shape_b)])
        return {
            "status": "ok",
            "images_processed": 1,
            "full_text": "hi",
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<p>hi</p>", "full_text": "hi", "image_name": "Pic", "discovered_index": 1},
            ],
        }

    def fake_insert(_ctx, _doc, _res, *, params=None, graphic=None):
        del params
        inserted_graphics.append(graphic)
        return "inserted", False

    with patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", side_effect=fake_selection):
        response = _run_prepared_rps(prepared)

    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert),
    ):
        out = _finish_vision_execution(prepared, response)

    assert out["ok"] is True
    assert inserted_graphics == [shape_b]


def test_rps_finish_vision_undo_unavailable_on_insert_uses_user_message():
    from plugin.doc.compound_undo import undo_unavailable_error, undo_unavailable_user_message
    from plugin.scripting.python_runner import _finish_vision_execution

    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_structure",
        params={},
    )
    response = {
        "vision_selection_result": {
            "status": "ok",
            "images_processed": 1,
            "individual_results": [
                {"status": "ok", "helper": "extract_structure", "html": "<p>x</p>", "full_text": "x", "image_name": "Img1", "discovered_index": 0}
            ],
        },
        "vision_graphics": [("Img1", None)],
    }
    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch(
            "plugin.vision.vision_egress.insert_vision_result",
            side_effect=undo_unavailable_error("this OCR insert"),
        ),
    ):
        out = _finish_vision_execution(prepared, response)

    assert out["ok"] is False
    assert undo_unavailable_user_message() in out["message"]
    assert "Do not repeat the call" not in out["message"]


def test_rps_vision_stopped_outcome_and_cancel_forwarding():
    scope = SendCancellation()
    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_text",
        params={"delete_source_image": True},
    )
    seen_cancel: list[object] = []

    def fake_selection(_c, _d, *, helper, params=None, insert_into_document=True, cancel=None, on_exported=None, on_discovered=None):
        del helper, params, insert_into_document, on_exported
        seen_cancel.append(cancel)
        on_discovered([("Img1", None)])
        stopped = user_stopped_payload("Cancelled by user.")
        stopped["individual_results"] = [
            {"status": "ok", "helper": "extract_text", "html": "<p>first</p>", "image_name": "Img1", "discovered_index": 0}
        ]
        return stopped

    with patch("plugin.scripting.python_runner.run_and_insert_vision_for_selection", side_effect=fake_selection):
        response = pr._run_prepared_rps(prepared, cancel=scope)

    assert seen_cancel == [scope]

    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch("plugin.scripting.python_runner.insert_vision_item", return_value="image_deleted"),
    ):
        out = pr._finish_vision_execution(prepared, response)

    assert out["ok"] is False
    assert out["stopped"] is True
    assert out["message"].startswith("Script stopped. (took ")
    assert "Source images deleted: 1." in out["message"]


def test_rps_vision_stopped_early_multi_image_reports_stopped():
    prepared = pr.PreparedVision(
        t0=0.0,
        doc=MagicMock(),
        ctx=MagicMock(),
        helper_name="extract_text",
        params={"delete_source_image": True},
    )
    response = {
        "vision_graphics": {},
        "vision_selection_result": {
            "status": "ok",
            "stopped": True,
            "partial": True,
            "images_processed": 1,
            "message": "Stopped after 1 of 2 images.",
            "individual_results": [
                {
                    "status": "ok",
                    "helper": "extract_text",
                    "html": "<p>a</p>",
                    "image_name": "Img1",
                    "discovered_index": 0,
                }
            ],
        },
    }

    with (
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
        patch("plugin.scripting.python_runner.insert_vision_item", return_value="image_deleted") as mock_insert,
    ):
        out = pr._finish_vision_execution(prepared, response)

    assert out["ok"] is False
    assert out["stopped"] is True
    assert "Source images deleted: 1." in out["message"]
    mock_insert.assert_called_once()
