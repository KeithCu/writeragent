# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for math_run_symbolic chat tool."""

from __future__ import annotations

import inspect
from unittest.mock import MagicMock, patch

import pytest

import plugin.scripting.venv.symbolic as symbolic_venv
from plugin.app import get_tools
from plugin.framework.errors import DocumentDisposedError
from plugin.framework.tool import prepare_tool_call
from plugin.scripting.helper_registry import names


def _tool():
    return get_tools().get("math_run_symbolic")


@pytest.fixture
def writer_ctx():
    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.ctx = MagicMock()
    ctx.doc_type = "writer"
    return ctx


@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_writer", return_value=False)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_happy_path(mock_run, mock_main_thread, mock_insert, writer_ctx):
    mock_run.return_value = {
        "status": "ok",
        "helper": "symbolic_simplify",
        "latex": "2",
        "text": "2",
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="symbolic_simplify", params={"expression": "(x+1)**2-x**2-2*x"})

    assert result["status"] == "ok"
    assert result.get("math_inserted") is True
    mock_run.assert_called_once()


def test_symbolic_math_requires_helper(writer_ctx):
    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="")
    assert result["status"] == "error"
    assert result["code"] == "SYMBOLIC_ERROR"
    assert result["message"] == "helper is required"


def test_symbolic_math_in_python_domain():
    with (
        patch("plugin.framework.uno_context.get_desktop", return_value=None),
        patch("plugin.writer.review_view_attachment.get_desktop", return_value=None),
    ):
        registry = get_tools()
    doc = MagicMock()
    doc.supportsService.return_value = True
    names = {t.name for t in registry.get_tools(doc=doc, active_domain="python", exclude_tiers=())}
    assert "math_run_symbolic" in names
    assert "python_run_script" in names

@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_writer", return_value=False)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_keeps_ipc_off_main_thread(mock_run, mock_main_thread, mock_insert, writer_ctx):
    inside = {"flag": False}

    def exec_main(fn, *args, **kwargs):
        inside["flag"] = True
        try:
            return fn(*args, **kwargs)
        finally:
            inside["flag"] = False

    def run(*_args, **_kwargs):
        assert not inside["flag"], "symbolic IPC must not run inside main.call"
        return {"status": "ok", "helper": "symbolic_simplify", "latex": "x", "text": "x"}

    def write(*_args, **_kwargs):
        assert inside["flag"], "doc write must run on the main thread"

    mock_main_thread.side_effect = exec_main
    mock_run.side_effect = run
    mock_insert.side_effect = write

    tool = _tool()
    result = tool.execute_safe(
        writer_ctx,
        helper="symbolic_simplify",
        params={"expression": "x"},
    )

    assert result["status"] == "ok"
    mock_run.assert_called_once()
    mock_insert.assert_called_once()
    mock_main_thread.assert_called_once()


def test_symbolic_math_not_offered_on_draw():
    from plugin.framework.doc_type import uno_services_for_doc_type_label
    from plugin.framework.tool import tool_supports_document

    tool = _tool()
    for label in ("draw", "impress"):
        assert not tool_supports_document(
            tool,
            doc_type=label,
            uno_services_supported=uno_services_for_doc_type_label(label),
        )
    for label in ("writer", "calc"):
        assert tool_supports_document(
            tool,
            doc_type=label,
            uno_services_supported=uno_services_for_doc_type_label(label),
        )


@pytest.mark.parametrize("doc_type", ["draw", "impress"])
def test_run_trusted_symbolic_rejects_draw(doc_type):
    from plugin.framework.errors import ToolExecutionError
    from plugin.scripting.helper_domain import run_domain

    with pytest.raises(ToolExecutionError) as exc_info:
        run_domain(
            "math",
            MagicMock(),
            MagicMock(),
            helper="symbolic_simplify",
            params={"expression": "x"},
            doc_type=doc_type,
        )
    assert "Writer or Calc" in str(exc_info.value)


@patch("plugin.framework.queue_executor.main.is_current", return_value=True)
def test_run_trusted_symbolic_rejects_non_writer_calc_without_hint(mock_main_thread):
    from plugin.framework.errors import ToolExecutionError
    from plugin.scripting.helper_domain import run_domain

    doc = MagicMock()
    doc.supportsService.return_value = False
    with pytest.raises(ToolExecutionError) as exc_info:
        run_domain(
            "math",
            MagicMock(),
            doc,
            helper="symbolic_simplify",
            params={"expression": "x"},
        )
    assert "Writer or Calc" in str(exc_info.value)


@patch("plugin.scripting.client.run_symbolic")
def test_run_trusted_symbolic_accepts_writer_without_hint(mock_client_run):
    from plugin.scripting.helper_domain import run_domain

    mock_client_run.return_value = {
        "status": "ok",
        "helper": "symbolic_simplify",
        "latex": "x",
        "text": "x",
    }
    doc = MagicMock()
    result = run_domain(
        "math",
        MagicMock(),
        doc,
        helper="symbolic_simplify",
        params={"expression": "x"},
        doc_type="writer",
    )
    assert result["status"] == "ok"
    mock_client_run.assert_called_once()


@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_forwards_tool_context_for_stop(mock_run, writer_ctx):
    mock_run.return_value = {"status": "ok", "helper": "symbolic_simplify", "latex": "x", "text": "x"}
    tool = _tool()
    tool.execute_safe(writer_ctx, helper="symbolic_simplify", params={"expression": "x"})
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == "math"
    assert mock_run.call_args.args[1] is writer_ctx
    assert mock_run.call_args.args[2] is writer_ctx.doc


@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_writer")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_does_not_insert_stopped_result(mock_run, mock_insert, writer_ctx):
    mock_run.return_value = {"status": "error", "code": "USER_STOPPED", "message": "Stopped."}
    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="symbolic_simplify", params={"expression": "x"})
    assert result == {"status": "error", "code": "USER_STOPPED", "message": "Stopped."}
    mock_insert.assert_not_called()
    assert "math_inserted" not in result


@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_rejects_non_object_params(mock_run, writer_ctx):
    tool = _tool()
    prep = prepare_tool_call(tool, writer_ctx, "math_run_symbolic", {"helper": "symbolic_simplify", "params": "x^2"})
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"
    mock_run.assert_not_called()


@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_rejects_unknown_param_key(mock_run, writer_ctx):
    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="solve_equation", params={"variabel": "t"})
    assert result["status"] == "error"
    assert result["code"] == "INVALID_PARAM"
    assert "variabel" in result["message"]
    assert "equation" in result["message"]
    mock_run.assert_not_called()


@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_rejects_extra_param_key(mock_run, writer_ctx):
    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="integrate", params={"expression": "x", "constant": "C"})
    assert result["status"] == "error"
    assert result["code"] == "INVALID_PARAM"
    assert "constant" in result["message"]
    mock_run.assert_not_called()


@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_accepts_the_latex_expression_alias(mock_run, writer_ctx):
    mock_run.return_value = {"status": "ok", "helper": "latex_to_math_object", "latex": "x^2", "text": "x^2"}
    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="latex_to_math_object", params={"expression": "x^2"})
    assert result["status"] == "ok"
    mock_run.assert_called_once()


@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_accepts_numeric_zero_param(mock_run, writer_ctx):
    mock_run.return_value = {"status": "ok", "helper": "integrate", "latex": "0", "text": "0"}
    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="integrate", params={"expression": "x", "lower": 0, "upper": 1})
    assert result["status"] == "ok"
    mock_run.assert_called_once()


@patch("plugin.calc.symbolic_math.refuse_while_user_types")
@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_doc")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_calc_does_not_claim_math_inserted(mock_run, mock_main_thread, mock_insert, _mock_refuse, writer_ctx):
    mock_run.return_value = {
        "status": "ok",
        "helper": "symbolic_simplify",
        "latex": "2",
        "text": "2",
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    writer_ctx.doc_type = "calc"

    tool = _tool()
    result = tool.execute_safe(writer_ctx, helper="symbolic_simplify", params={"expression": "2"})

    assert result["status"] == "ok"
    assert result["math_inserted"] is False
    assert result["message"] == "Symbolic result written to active sheet"


@pytest.mark.parametrize(
    ("doc_type", "insert_err", "run_err", "expected_code", "expected_sub"),
    [
        ("calc", "The result needs A1:B3, but 5 cell(s) there are not empty (first: A1). Nothing was written; clear them or start elsewhere.", None, "CALC_ERROR", "first: A1"),
        ("writer", None, DocumentDisposedError("gone"), "DOCUMENT_DISPOSED", None),
        ("writer", None, RuntimeError("boom"), "TOOL_EXECUTION_ERROR", "Tool execution failed: boom"),
    ],
)
@patch("plugin.calc.symbolic_math.refuse_while_user_types")
@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_doc")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_error_passthrough(mock_run, mock_main_thread, mock_insert, _mock_refuse, writer_ctx, doc_type, insert_err, run_err, expected_code, expected_sub):
    from plugin.framework.errors import CalcError

    writer_ctx.doc_type = doc_type
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    mock_run.return_value = {"status": "ok", "helper": "differentiate", "latex": "2 x", "text": "2*x"}
    mock_run.side_effect = run_err
    mock_insert.side_effect = CalcError(insert_err) if insert_err is not None else None

    result = _tool().execute_safe(writer_ctx, helper="differentiate", params={"expression": "x^2", "variable": "x"})
    assert result["status"] == "error"
    assert result["code"] == expected_code
    if expected_sub is not None:
        assert expected_sub in result["message"]


@patch("plugin.calc.symbolic_math.refuse_while_user_types")
@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_doc")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_calc_error_preserves_code_and_details(mock_run, mock_main_thread, mock_insert, _mock_refuse, writer_ctx):
    from plugin.framework.errors import CalcError

    writer_ctx.doc_type = "calc"
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    mock_run.return_value = {"status": "ok", "helper": "differentiate", "latex": "2 x", "text": "2*x"}
    mock_insert.side_effect = CalcError("occupied", code="SPILL_BLOCKED", details={"needed_range": "A1:B3"})

    result = _tool().execute_safe(writer_ctx, helper="differentiate", params={"expression": "x^2", "variable": "x"})
    assert result["status"] == "error"
    assert result["code"] == "SPILL_BLOCKED"
    assert result["details"] == {"needed_range": "A1:B3"}


@patch("plugin.calc.symbolic_math.refuse_while_user_types")
@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_doc")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_calc_refuses_while_user_types(mock_run, mock_main_thread, mock_insert, mock_refuse, writer_ctx):
    from plugin.framework.errors import CalcError

    writer_ctx.doc_type = "calc"
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    mock_run.return_value = {"status": "ok", "helper": "latex_to_math_object", "latex": "x^2", "text": "x^2"}
    mock_refuse.side_effect = CalcError(
        "The user is typing in a cell. Nothing was changed; try again in a moment, or ask the user to press Enter.",
        code="USER_IS_TYPING",
    )

    result = _tool().execute_safe(writer_ctx, helper="latex_to_math_object", params={"latex": "x^2"})
    assert result["status"] == "error"
    assert result["code"] == "USER_IS_TYPING"
    mock_run.assert_called_once()
    mock_refuse.assert_called_once_with(writer_ctx.ctx, writer_ctx.doc)
    mock_insert.assert_not_called()


def test_symbolic_math_unknown_helper_has_code(writer_ctx):
    result = _tool().execute_safe(writer_ctx, helper="nope")
    assert result == {"status": "error", "code": "SYMBOLIC_ERROR", "message": "Unknown helper 'nope'"}


@pytest.mark.parametrize("helper", sorted(names("symbolic")))
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_accepted_keys_match_child_signatures(mock_run, writer_ctx, helper):
    expected = set(inspect.signature(getattr(symbolic_venv, helper)).parameters)
    if helper == "latex_to_math_object":
        expected.add("expression")

    result = _tool().execute_safe(writer_ctx, helper=helper, params={"not_a_param": 1})
    assert result["status"] == "error"
    assert result["code"] == "INVALID_PARAM"
    accepted = set(result["message"].split("Accepted: ")[1].rstrip(".").split(", "))
    assert accepted == expected
    mock_run.assert_not_called()


@pytest.mark.parametrize("mode", ["off", "record"])
@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_writer", return_value=True)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_writer_flags_recorded_insert(mock_run, mock_main_thread, _mock_insert, writer_ctx, mode):
    mock_run.return_value = {
        "status": "ok",
        "helper": "symbolic_simplify",
        "latex": "2",
        "text": "2",
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode):
        result = _tool().execute_safe(writer_ctx, helper="symbolic_simplify", params={"expression": "1+1"})

    assert result["status"] == "ok"
    assert result["tracked"] is True
    assert result["pending_review"] is True
    if mode == "off":
        assert "review_mode" not in result
    else:
        assert result["review_mode"] == "record"


@patch("plugin.calc.symbolic_math.insert_symbolic_result_into_writer", return_value=False)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.symbolic_math.run_domain")
def test_symbolic_math_writer_unrecorded_has_no_tracked(mock_run, mock_main_thread, _mock_insert, writer_ctx):
    mock_run.return_value = {
        "status": "ok",
        "helper": "symbolic_simplify",
        "latex": "2",
        "text": "2",
    }
    mock_main_thread.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    result = _tool().execute_safe(writer_ctx, helper="symbolic_simplify", params={"expression": "1+1"})

    assert result["status"] == "ok"
    assert "tracked" not in result
    assert "pending_review" not in result
