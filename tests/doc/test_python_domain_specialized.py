# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
"""Tests for the two-level python specialized agent (python_delegate_domains)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.calc.cells import SortRange
from plugin.calc.sheets import ListSheets
from plugin.contrib.smolagents.memory import FinalAnswerStep
from plugin.doc.document_research_tools import ListNearbyFiles
from plugin.doc.python_domain_specialized import (
    DelegateToolDomains,
    gather_domain_tools,
    normalize_domain_list,
    run_inner_domain_tool_agent,
    validate_requested_domains,
)
from plugin.doc.specialized_base import DelegateToSubagent
from plugin.doc.specialized_catalog import NO_EDIT_TOOL_NOTE
from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry, prepare_tool_call
from plugin.writer.specialized.footnotes import FootnotesInsert
from plugin.writer.specialized_base import (
    SpecializedWorkflowFinished,
    ToolWriterFootnoteBase,
    ToolWriterShapeBase,
)
from tests.doc.test_specialized_base import _mock_get_config_for_sub_agent


class _ShapeUpsertProbe(ToolWriterShapeBase):
    name = "shape_upsert"
    description = "Create or edit one shape."
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "create or edit."},
        },
        "required": ["action"],
    }

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _ShapeUpsertManyProbe(ToolWriterShapeBase):
    name = "shape_upsert_many"
    description = "Create or edit several shapes."
    parameters = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _ShapeDeleteManyProbe(ToolWriterShapeBase):
    name = "shape_delete_many"
    description = "Delete several shapes."
    parameters = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _VenvScriptProbe(ToolBase):
    """Fetched by name. Not a shapes-domain tool, so gather must not rely on active_domain."""

    name = "python_run_script"
    description = "Run a Python script in the user venv."
    tier = "specialized"
    parameters = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Script body."},
        },
        "required": ["code"],
    }

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _ShapeProbe(ToolWriterShapeBase):
    name = "shape_get_summary"
    description = "Summarize shapes on the page, including position and type."
    parameters = {
        "type": "object",
        "properties": {
            "page": {"type": "integer", "description": "0-based page index to summarize."},
        },
        "required": ["page"],
    }

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _NestedDelegateProbe(ToolWriterFootnoteBase):
    """Same name as the outer hop, registered on footnotes, so gather must drop it."""

    name = "python_delegate_domains"
    description = "Must not be given to the inner domain agent."
    parameters = {"type": "object", "properties": {}}

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _FailingFootnoteProbe(ToolWriterFootnoteBase):
    name = "failing_footnote_tool"
    description = "Always fails."
    parameters = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx, **kwargs):
        return {"status": "error", "message": "Failed to insert the note"}


def _ctx(registry: ToolRegistry, doc_type: str, service: str, **extra):
    doc = MagicMock()
    doc.supportsService = lambda svc, service=service: svc == service
    send_cancellation = extra.pop("send_cancellation", None)
    services_list = (service,) if service else ()
    uno_services_supported = extra.pop("uno_services_supported", services_list)
    caller = extra.pop("caller", "chat")
    return ToolContext(
        doc,
        MagicMock(),
        doc_type,
        {"tools": registry},
        caller=caller,
        send_cancellation=send_cancellation,
        uno_services_supported=uno_services_supported,
        **extra,
    )


def test_normalize_domain_list_dedupes():
    names, err = normalize_domain_list([" footnotes ", "shapes", "footnotes"])
    assert err is None
    assert names == ["footnotes", "shapes"]
    names, err = normalize_domain_list([])
    assert names is None
    assert err
    names, err = normalize_domain_list(123)
    assert names is None
    assert err and "list" in err


def test_validate_domains_by_app():
    message, code = validate_requested_domains(["footnotes", "shapes"], "Writer")
    assert message is None and code is None
    message, code = validate_requested_domains(["sheets"], "Writer")
    assert code == "UNKNOWN_SPECIALIZED_DOMAIN"
    assert message and "sheets" in message
    message, code = validate_requested_domains(["python"], "Writer")
    assert code == "PYTHON_DOMAIN_NOT_NESTED"
    message, code = validate_requested_domains(["python", "not_a_domain"], "Calc")
    assert code == "UNKNOWN_SPECIALIZED_DOMAIN"
    assert message and "python" in message and "not_a_domain" in message
    message, code = validate_requested_domains(["speaker_notes"], "Draw")
    assert message is None
    message, code = validate_requested_domains(["ppt-master"], "Draw")
    assert code == "UNKNOWN_SPECIALIZED_DOMAIN"

    message, code = validate_requested_domains(["web_research"], "Writer")
    assert message is None and code is None
    message, code = validate_requested_domains(["web_research"], "Writer", caller="mcp")
    assert code == "UNKNOWN_SPECIALIZED_DOMAIN"
    known_part = (message or "").split("Known domains:", 1)[1]
    assert "web_research" not in known_part
    assert "mcp" not in known_part


def test_delegate_tool_domains_rejects_unknown_and_python_and_empty():
    registry = ToolRegistry(services={})
    tool = DelegateToolDomains()
    ctx = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    missing = tool.execute(ctx, domains=[], task="add a note")
    assert missing["status"] == "error"
    assert missing.get("code") == "DOMAINS_REQUIRED"

    no_task = tool.execute(ctx, domains=["footnotes"], task="  ")
    assert no_task["status"] == "error"
    assert no_task.get("code") == "TASK_REQUIRED"

    unknown = tool.execute(ctx, domains=["sheets"], task="add a sheet")
    assert unknown["status"] == "error"
    assert unknown.get("code") == "UNKNOWN_SPECIALIZED_DOMAIN"
    assert "sheets" in unknown["message"]

    nested = tool.execute(ctx, domains=["python"], task="compute a prime")
    assert nested["status"] == "error"
    assert nested.get("code") == "PYTHON_DOMAIN_NOT_NESTED"

    mcp_ctx = _ctx(registry, "writer", "com.sun.star.text.TextDocument", caller="mcp")
    mcp_chat_only = tool.execute(mcp_ctx, domains=["web_research"], task="search")
    assert mcp_chat_only["status"] == "error"
    assert mcp_chat_only.get("code") == "UNKNOWN_SPECIALIZED_DOMAIN"


def test_delegate_tool_domains_rejects_non_string_or_missing_task():
    registry = ToolRegistry(services={})
    tool = DelegateToolDomains()
    ctx = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    for bad in (True, ["do it"]):
        prepared = prepare_tool_call(tool, ctx, tool.name, {"domains": ["footnotes"], "task": bad})
        assert prepared.error is not None and prepared.error["code"] == "VALIDATION_ERROR"
        assert "task" in prepared.error["message"]
    missing = prepare_tool_call(tool, ctx, tool.name, {"domains": ["footnotes"]})
    assert missing.error is not None and "Missing required parameter: task" in missing.error["message"]
    assert tool.execute(ctx, domains=["footnotes"])["code"] == "TASK_REQUIRED"
    assert tool.execute(ctx, task="x")["code"] == "DOMAINS_REQUIRED"


def test_delegate_tool_domains_visible_on_python_domain_for_each_app():
    registry = ToolRegistry(services={})
    registry.register(DelegateToolDomains())
    registry.register(SpecializedWorkflowFinished())
    cases = (
        ("writer", "com.sun.star.text.TextDocument"),
        ("calc", "com.sun.star.sheet.SpreadsheetDocument"),
        ("draw", "com.sun.star.drawing.DrawingDocument"),
    )
    for doc_type, service in cases:
        doc = MagicMock()
        doc.supportsService = lambda svc, service=service: svc == service
        names = {
            tool.name
            for tool in registry.get_tools(doc=doc, doc_type=doc_type, active_domain="python", exclude_tiers=())
        }
        assert "python_delegate_domains" in names
        assert "workflow_finished" in names
        default_names = {tool.name for tool in registry.get_tools(doc=doc, doc_type=doc_type)}
        assert "python_delegate_domains" not in default_names


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
def test_run_inner_domain_tool_agent_unions_full_schemas(mock_executor_cls, mock_build):
    mock_build.return_value = MagicMock()
    mock_executor_cls.return_value.execute_safe.return_value = {
        "status": "ok",
        "finished": True,
        "answer": "Inserted the footnote.",
        "message": "Specialized task complete. Normal toolset restored.",
    }

    registry = ToolRegistry(services={})
    registry.register(FootnotesInsert())
    registry.register(_ShapeProbe())
    registry.register(_ShapeUpsertProbe())
    registry.register(_ShapeUpsertManyProbe())
    registry.register(_ShapeDeleteManyProbe())
    registry.register(_VenvScriptProbe())
    registry.register(_NestedDelegateProbe())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")
    parent.append_thinking_callback = MagicMock()
    parent.status_callback = MagicMock()
    active_domain_sentinel = "parent_active_domain"

    def approval_cb(s):
        return True

    def chat_append_cb(s):
        return None

    active_page_sentinel = 7

    parent.active_domain = active_domain_sentinel
    parent.approval_callback = approval_cb
    parent.chat_append_callback = chat_append_cb
    parent.active_page_index = active_page_sentinel

    result = run_inner_domain_tool_agent(parent, ["footnotes", "shapes"], "Add a footnote and summarize shapes")
    assert result["status"] == "ok"
    assert result["domains"] == ["footnotes", "shapes"]
    assert "result" not in result
    assert result["answer"] == "Inserted the footnote."

    tools_arg = mock_build.call_args[0][1]
    by_name = {tool.name: tool for tool in tools_arg}
    assert "footnote_insert" in by_name
    assert "shape_get_summary" in by_name
    assert "shape_upsert" in by_name
    assert "shape_upsert_many" in by_name
    assert "shape_delete_many" in by_name
    assert "python_run_script" in by_name
    assert "python_delegate_domains" not in by_name
    assert tools_arg[-1].name == "workflow_finished"
    note = by_name["footnote_insert"].inputs["note"]
    assert note["enum"] == ["footnote", "endnote"]
    assert note["nullable"] is False

    inner_ctx = mock_build.call_args[0][0]
    assert inner_ctx.doc is parent.doc
    assert inner_ctx.send_cancellation is parent.send_cancellation
    assert inner_ctx.status_callback is parent.status_callback
    assert inner_ctx.approval_callback is approval_cb
    assert inner_ctx.chat_append_callback is chat_append_cb
    assert inner_ctx.active_page_index == active_page_sentinel
    assert inner_ctx.active_domain is None
    assert inner_ctx.read_only_target is False
    assert inner_ctx.python_tool_domain == "footnotes,shapes,core"
    from plugin.chatbot.smol_examples import get_examples_block
    from plugin.scripting.host_rpc import format_script_api_catalog, resolve_allowed_tools
    from plugin.scripting.writeragent_api import DOMAIN_TOOLS

    allowed = resolve_allowed_tools(inner_ctx.python_tool_domain)
    assert allowed is not None
    assert set(DOMAIN_TOOLS["core"]) <= allowed
    assert "shape_upsert" in allowed
    assert "shape_upsert_many" in allowed
    assert "footnote_insert" in allowed
    assert "document_list_open" in allowed
    assert "document_undo" in allowed
    assert "python_run_script" not in allowed
    instructions = mock_build.call_args.kwargs["instructions"]
    assert "not LLM tools" not in instructions
    assert format_script_api_catalog(["footnotes", "shapes"]) in instructions
    from plugin.framework.prompts import WRITER_REVIEW_MODES_RULES

    assert WRITER_REVIEW_MODES_RULES in instructions
    assert mock_build.call_args.kwargs["final_answer_tool_name"] == "workflow_finished"
    # Inner loop must use the script examples block, not the outer *:python block that calls python_delegate_domains.
    assert mock_build.call_args.kwargs["examples_block"] == get_examples_block("domain_tools:shapes")


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
@patch("plugin.doc.python_domain_specialized.format_shapes_canvas_context")
def test_shapes_domain_includes_canvas_context_from_main_thread(mock_canvas, mock_executor_cls, mock_build):
    """Inner shapes instructions get the same canvas line as the shapes specialized loop."""
    mock_canvas.return_value = " Document canvas (Writer): paper 210.0 x 297.0 mm"
    mock_build.return_value = MagicMock()
    mock_executor_cls.return_value.execute_safe.return_value = {
        "status": "ok",
        "finished": True,
        "answer": "placed",
        "message": "Specialized task complete. Normal toolset restored.",
    }

    registry = ToolRegistry(services={})
    registry.register(_ShapeProbe())
    registry.register(FootnotesInsert())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    def _call(fn, *args, timeout=30.0, bound_scope=None, **kwargs):
        return fn(*args, **kwargs)

    with patch("plugin.framework.queue_executor.main.is_current", return_value=False), patch(
        "plugin.framework.queue_executor.main.call", side_effect=_call
    ) as mock_main:
        result = run_inner_domain_tool_agent(parent, ["shapes"], "Place a ring of circles")

    assert result["status"] == "ok"
    mock_canvas.assert_called_once_with(parent.doc)
    assert mock_main.called
    from plugin.scripting.host_rpc import format_script_api_catalog

    instructions = mock_build.call_args.kwargs["instructions"]
    assert mock_canvas.return_value.strip() in instructions
    assert format_script_api_catalog(["shapes"]) in instructions
    shapes_ctx = mock_build.call_args[0][0]
    assert shapes_ctx.python_tool_domain == "shapes,core"

    mock_canvas.reset_mock()
    run_inner_domain_tool_agent(parent, ["footnotes"], "Add a note")
    mock_canvas.assert_not_called()
    footnotes_instructions = mock_build.call_args.kwargs["instructions"]
    assert mock_canvas.return_value.strip() not in footnotes_instructions
    assert format_script_api_catalog(["shapes"]) not in footnotes_instructions
    assert format_script_api_catalog(["footnotes"]) in footnotes_instructions
    assert mock_build.call_args[0][0].python_tool_domain == "footnotes,core"


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
def test_run_inner_domain_tool_agent_calc_union(mock_executor_cls, mock_build):
    mock_build.return_value = MagicMock()
    mock_executor_cls.return_value.execute_safe.return_value = {
        "status": "ok",
        "finished": True,
        "answer": "sorted",
        "message": "Specialized task complete. Normal toolset restored.",
    }

    registry = ToolRegistry(services={})
    registry.register(SortRange())
    registry.register(ListSheets())
    registry.register(_ShapeUpsertProbe())
    registry.register(_ShapeUpsertManyProbe())
    registry.register(FootnotesInsert())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "calc", "com.sun.star.sheet.SpreadsheetDocument")

    result = run_inner_domain_tool_agent(parent, ["sheets", "ranges"], "List sheets and sort A1:B10")
    assert result["status"] == "ok"
    tools_arg = mock_build.call_args[0][1]
    names = {tool.name for tool in tools_arg}
    assert "sheet_list" in names
    assert "sort_range" in names
    assert "footnote_insert" not in names
    by_name = {tool.name: tool for tool in tools_arg}
    assert by_name["sort_range"].inputs["range"]["type"] == "array"
    assert "shape_upsert" not in names
    assert "shape_upsert_many" not in names
    inner_ctx = mock_build.call_args[0][0]
    assert inner_ctx.python_tool_domain == "sheets,ranges,core"
    from plugin.scripting.host_rpc import resolve_allowed_tools

    allowed = resolve_allowed_tools(inner_ctx.python_tool_domain)
    assert allowed is not None
    assert "sheet_list" in allowed
    assert "sort_range" in allowed
    assert "shape_upsert" not in allowed
    assert "shape_upsert_many" not in allowed
    assert "document_undo" in allowed
    assert "python_run_script" not in allowed
    calc_instructions = mock_build.call_args.kwargs["instructions"]
    assert "for item in wa.sheet" in calc_instructions
    assert "wa.document.undo" in calc_instructions
    assert "wa.shape.upsert" not in calc_instructions
    from plugin.framework.prompts import WRITER_REVIEW_MODES_RULES, WRITER_REVIEW_MODES_SHORT

    assert WRITER_REVIEW_MODES_RULES not in calc_instructions
    assert WRITER_REVIEW_MODES_SHORT not in calc_instructions


def test_gather_domain_tools_without_shapes_omits_shape_tools_on_writer():
    """On Writer, where shape probes match uno_services, omitting shapes drops them from the inner list and allowlist."""
    from plugin.scripting.host_rpc import inner_script_tool_domain, resolve_allowed_tools

    registry = ToolRegistry(services={})
    registry.register(FootnotesInsert())
    registry.register(_ShapeUpsertProbe())
    registry.register(_ShapeUpsertManyProbe())
    registry.register(_VenvScriptProbe())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    names = {tool.name for tool in gather_domain_tools(parent, ["footnotes"])}
    assert "footnote_insert" in names
    assert "shape_upsert" not in names
    assert "shape_upsert_many" not in names

    allowed = resolve_allowed_tools(inner_script_tool_domain(["footnotes"]))
    assert allowed is not None
    assert "footnote_insert" in allowed
    assert "shape_upsert" not in allowed
    assert "shape_upsert_many" not in allowed


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
def test_run_inner_domain_tool_agent_prose_is_incomplete(mock_executor_cls, mock_build):
    mock_build.return_value = MagicMock()
    mock_executor_cls.return_value.execute_safe.return_value = "I could not place the shapes."

    registry = ToolRegistry(services={})
    registry.register(FootnotesInsert())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    result = run_inner_domain_tool_agent(parent, ["footnotes"], "Add a note")
    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "I could not place the shapes."
    assert "result" not in result


def test_run_inner_domain_tool_agent_inner_tool_error_is_error():
    registry = ToolRegistry(services={})
    registry.register(_FailingFootnoteProbe())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    def fake_run_inner(inner_ctx, tools, **kwargs):
        by_name = {tool.name: tool for tool in tools}
        by_name["failing_footnote_tool"]()
        return by_name["workflow_finished"](answer="Tried the note")

    with patch("plugin.doc.python_domain_specialized.run_inner_tool_agent", side_effect=fake_run_inner):
        result = run_inner_domain_tool_agent(parent, ["footnotes"], "Add a note")

    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"
    # Discussion #2268: the finish answer is delivered once, in answer only.
    assert result["message"] == "Failed to insert the note"
    assert result["error"] == result["message"]
    assert result["answer"] == "Tried the note"
    assert result["domains"] == ["footnotes"]
    assert result["edits"] == {}
    assert result["tool_errors"] == [{"tool": "failing_footnote_tool", "message": "Failed to insert the note"}]


@pytest.mark.parametrize(
    ("tool_cls", "domain", "call_tool_name", "answer", "expect_no_edit_note"),
    [
        pytest.param(FootnotesInsert, "footnotes", None, "No footnote added", True, id="editing_finish_only_has_note"),
        pytest.param(ListNearbyFiles, "document_research", None, "Research completed", False, id="readonly_finish_only_no_note"),
        pytest.param(ListNearbyFiles, "document_research", "research_list_nearby_files", "Found files", False, id="readonly_with_call_no_note"),
    ],
)
def test_run_inner_domain_tool_agent_finish_only_and_read_only_note(
    tool_cls,
    domain,
    call_tool_name,
    answer,
    expect_no_edit_note,
):

    registry = ToolRegistry(services={})
    registry.register(tool_cls())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    def fake_run_inner(inner_ctx, tools, **kwargs):
        by_name = {tool.name: tool for tool in tools}
        if call_tool_name is not None:
            by_name[call_tool_name]()
        return by_name["workflow_finished"](answer=answer)

    with (
        patch.object(ListNearbyFiles, "execute", return_value={"status": "ok", "files": []}),
        patch("plugin.doc.python_domain_specialized.run_inner_tool_agent", side_effect=fake_run_inner),
    ):
        result = run_inner_domain_tool_agent(parent, [domain], "Task")

    assert result["status"] == "ok"
    assert result["finished"] is True
    assert result["domains"] == [domain]
    assert result["answer"] == answer
    if expect_no_edit_note:
        assert result.get("note") == NO_EDIT_TOOL_NOTE
    else:
        assert "note" not in result


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
def test_run_inner_domain_tool_agent_user_stop_keeps_code_and_reports_no_edits(mock_executor_cls, mock_build):
    mock_build.return_value = MagicMock()
    mock_executor_cls.return_value.execute_safe.return_value = {
        "status": "error",
        "code": "USER_STOPPED",
        "message": "Domain tool agent stopped by user.",
    }

    registry = ToolRegistry(services={})
    registry.register(FootnotesInsert())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    result = run_inner_domain_tool_agent(parent, ["footnotes"], "Add a note")
    assert result == {
        "status": "error",
        "code": "USER_STOPPED",
        "message": "Domain tool agent stopped by user.",
        "edits": {},
        "note": NO_EDIT_TOOL_NOTE,
    }
    assert "domains" not in result


def test_gather_domain_tools_marshals_off_main_thread():
    registry = ToolRegistry(services={})
    registry.register(FootnotesInsert())
    registry.register(_VenvScriptProbe())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    def _call(fn, *args, timeout=30.0, bound_scope=None, **kwargs):
        return fn(*args, **kwargs)

    with patch("plugin.framework.queue_executor.main.is_current", return_value=False), patch(
        "plugin.framework.queue_executor.main.call", side_effect=_call
    ) as mock_main:
        tools = gather_domain_tools(parent, ["footnotes"])
    assert mock_main.called
    assert {tool.name for tool in tools} >= {"footnote_insert", "workflow_finished"}
    names = [tool.name for tool in tools]
    assert names.count("workflow_finished") == 1
    assert names.count("python_run_script") == 1
    assert names[-1] == "workflow_finished"


@patch("plugin.doc.python_domain_specialized.run_inner_domain_tool_agent", return_value={"status": "ok", "domains": ["footnotes"], "result": "noted"})
def test_delegate_tool_domains_execute_returns_inner_result(mock_inner):
    registry = ToolRegistry(services={})
    ctx = _ctx(registry, "writer", "com.sun.star.text.TextDocument")
    result = DelegateToolDomains().execute(ctx, domains=[" footnotes ", "footnotes"], task=" Add the note ")
    assert result["status"] == "ok"
    assert result["result"] == "noted"
    mock_inner.assert_called_once()
    assert mock_inner.call_args[0][1] == ["footnotes"]
    assert mock_inner.call_args[0][2] == "Add the note"


@patch(
    "plugin.chatbot.smol_agent.get_config",
    side_effect=_mock_get_config_for_sub_agent,
)
@patch("plugin.chatbot.smol_agent.get_api_config", create=True)
@patch("plugin.chatbot.smol_agent.WriterAgentToolCallingAgent")
@patch("plugin.chatbot.smol_agent.WriterAgentSmolModel")
@patch("plugin.chatbot.smol_agent.LlmClient")
@patch("plugin.doc.specialized_base.format_shapes_canvas_context")
def test_python_outer_delegation_gets_delegate_tool_domains_and_hint(
    mock_canvas,
    mock_llm,
    mock_smol_model,
    mock_agent_class,
    mock_get_config,
    _mock_get_config,
):
    registry = ToolRegistry(services={})
    registry.register(DelegateToolDomains())
    registry.register(SpecializedWorkflowFinished())
    registry.register(DelegateToSubagent())

    mock_get_config.return_value = {}
    mock_agent_instance = MagicMock()
    mock_agent_instance.run.return_value = [FinalAnswerStep(output="done")]
    mock_agent_class.return_value = mock_agent_instance

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService = lambda svc: svc == "com.sun.star.text.TextDocument"
    ctx.ctx = MagicMock()
    ctx.services = {"tools": registry}
    ctx.send_cancellation = None
    ctx.doc_type = "writer"

    gateway = registry.get("delegate_to_subagent")
    result = gateway.execute_safe(ctx, domain="python", task="Add a footnote after the revenue sentence")
    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    smol_tools = mock_agent_class.call_args.kwargs.get("tools", [])
    by_name = {tool.name: tool for tool in smol_tools}
    assert "python_delegate_domains" in by_name
    assert "workflow_finished" in by_name
    domains_input = by_name["python_delegate_domains"].inputs["domains"]
    assert domains_input["type"] == "array"
    assert domains_input["minItems"] == 1
    assert domains_input["items"]["type"] == "string"
    assert "task" in by_name["python_delegate_domains"].inputs
    from plugin.framework.prompts import WRITER_REVIEW_MODES_RULES

    instructions = mock_agent_class.call_args.kwargs.get("instructions") or ""
    assert WRITER_REVIEW_MODES_RULES in instructions
    mock_canvas.assert_not_called()


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
def test_run_inner_domain_tool_agent_read_only_writer_uses_short_review_rules(mock_executor_cls, mock_build):
    from plugin.framework.prompts import WRITER_REVIEW_MODES_RULES, WRITER_REVIEW_MODES_SHORT
    from plugin.writer.specialized_base import ToolWriterStructuralBase

    class _StructuralProbe(ToolWriterStructuralBase):
        name = "nav_probe"
        description = "Read-only structural probe."
        parameters = {"type": "object", "properties": {}}
        is_mutation = False

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    mock_build.return_value = MagicMock()
    mock_executor_cls.return_value.execute_safe.return_value = {
        "status": "ok",
        "finished": True,
        "answer": "inspected",
        "message": "Specialized task complete. Normal toolset restored.",
    }
    registry = ToolRegistry(services={})
    registry.register(_StructuralProbe())
    registry.register(SpecializedWorkflowFinished())
    parent = _ctx(registry, "writer", "com.sun.star.text.TextDocument")

    result = run_inner_domain_tool_agent(parent, ["structural"], "Inspect headings")
    assert result["status"] == "ok"
    instructions = mock_build.call_args.kwargs["instructions"]
    assert WRITER_REVIEW_MODES_SHORT in instructions
    assert WRITER_REVIEW_MODES_RULES not in instructions
    assert "Document canvas" not in instructions
