# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Threading tests for specialized delegation setup (UNO on main thread)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest

from plugin.calc.base import ToolCalcSpecialBase
from plugin.calc.sheets import ListSheets
from plugin.doc.specialized_base import DelegateToSubagent
from plugin.chatbot.smol_agent import SmolToolAdapter
from plugin.contrib.smolagents.memory import FinalAnswerStep
from plugin.doc.peer_message import SendPeerResult, SendPeerWork
from plugin.framework.errors import DocumentDisposedError
from plugin.framework import thread_guard as tg
from plugin.doc.peer_prompt import get_peer_inner_choice_block
from plugin.framework.prompts import get_document_research_workflow_hint
from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry
from plugin.framework.uno_context import get_runtime_uid
from plugin.framework.worker_pool import run_in_background
from plugin.writer.specialized.footnotes import FootnotesList
from plugin.writer.specialized_base import ToolWriterShapeBase
from tests.framework.thread_safety import start_uno_thread_safety_session


class _DummyAnalysisBase(ToolCalcSpecialBase):
    # Domain-less intermediate base: a direct ToolCalcSpecialBase subclass with a
    # domain would leak "analysis" into the discovery catalog for the whole test run.
    specialized_domain: ClassVar[str | None] = None
    required_core_tools: ClassVar[frozenset[str] | None] = frozenset(["get_sheet_summary"])


class _DummyAnalysisTool(_DummyAnalysisBase):
    specialized_domain = "analysis"
    name = "dummy_analysis_tool"
    description = "test"
    parameters = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


class _DummyFootnotesList(FootnotesList):
    """Registered footnotes domain tool for writer delegate tests."""

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "footnotes": [], "endnotes": []}

class _DummyShapeTool(ToolBase):
    name = "shape_upsert"
    description = "test"
    parameters = {"type": "object", "properties": {}, "required": []}
    tier = "specialized"
    uno_services = ["com.sun.star.text.TextDocument"]

    def execute(self, ctx, **kwargs):
        return {"status": "ok"}


# Mark as shapes domain via base mixin pattern used in production tools
class _DummyShapeToolRegistered(_DummyShapeTool, ToolWriterShapeBase):
    pass


class _DummyDocResearchTool(ToolBase):
    name = "research_grep_nearby_files"
    description = "test"
    parameters = {"type": "object", "properties": {}, "required": []}
    tier = "specialized"
    specialized_domain: ClassVar[str | None] = "document_research"
    specialized_cross_cutting: ClassVar[bool] = True

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "matches": []}


@pytest.fixture
def smol_agent_mocks():
    mock_agent_instance = MagicMock()
    mock_agent_instance.run.return_value = [FinalAnswerStep(output="done")]
    with (
        patch(
            "plugin.chatbot.smol_agent.get_config",
            side_effect=lambda key: 25 if key == "chatbot.max_tool_rounds" else 1024,
        ),
        patch("plugin.chatbot.smol_agent.get_api_config", return_value={"model": "test/model"}),
        patch("plugin.chatbot.smol_agent.WriterAgentToolCallingAgent", return_value=mock_agent_instance) as mock_agent_class,
        patch("plugin.chatbot.smol_agent.WriterAgentSmolModel"),
        patch("plugin.chatbot.smol_agent.LlmClient"),
    ):
        yield SimpleNamespace(agent_class=mock_agent_class, agent_instance=mock_agent_instance)


def _mk_ctx(*tools, doc_type: str = "writer", doc=None):
    registry = ToolRegistry(MagicMock())
    for tool in tools:
        registry.register(tool)

    if doc is None:
        doc = MagicMock()
        doc.supportsService.return_value = True

    ctx = MagicMock()
    ctx.services = {"tools": registry}
    ctx.doc = doc
    ctx.ctx = MagicMock()
    ctx.doc_type = doc_type
    ctx.stop_checker = lambda: False
    return registry, ctx


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_delegate_marshals_spreadsheet_context_to_main_thread(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(_DummyAnalysisTool(), DelegateToSubagent(), doc_type="calc")

    gateway = registry.get("delegate_to_subagent")
    result = gateway.execute_safe(ctx, domain="analysis", task="Describe sales data")

    assert result["status"] == "incomplete"
    mock_execute_on_main.assert_called()
    mock_get_calc_context.assert_called_once_with(ctx.doc, ctx=ctx.ctx)

    instructions = smol_agent_mocks.agent_class.call_args.kwargs["instructions"]
    assert "[SPREADSHEET CONTEXT]" in instructions
    assert "Sheets: Sheet1" in instructions


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_delegate_disposed_context_reports_document_disposed(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    mock_get_calc_context.side_effect = DocumentDisposedError("doc closed")
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(_DummyAnalysisTool(), DelegateToSubagent(), doc_type="calc")

    gateway = registry.get("delegate_to_subagent")
    assert gateway is not None
    result = gateway.execute_safe(ctx, domain="analysis", task="Describe sales data")

    assert result["status"] == "error"
    assert result["code"] == "DOCUMENT_DISPOSED"


@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_delegate_guard_proxied_doc_presence_is_identity_safe(
    mock_get_calc_context,
    smol_agent_mocks,
):
    """Regression: truthiness on guard-proxied ctx.doc trips UNO bool on MCP/long-running worker."""
    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"

    raw_doc = MagicMock()
    raw_doc.supportsService.return_value = True
    # MagicMock bypasses guard_uno(); wrap explicitly so __bool__ asserts main thread.
    proxied_doc = tg._UnoThreadGuardProxy(raw_doc)

    registry, ctx = _mk_ctx(_DummyAnalysisTool(), DelegateToSubagent(), doc_type="calc", doc=proxied_doc)

    gateway = registry.get("delegate_to_subagent")
    session = start_uno_thread_safety_session()
    was_guard = tg.GUARD_ON
    tg.GUARD_ON = True
    err: BaseException | None = None
    result: dict | None = None
    try:
        # Avoid modal MessageBox if a violation fires during the run.
        with patch.object(tg, "_notify_thread_violation"):

            def worker():
                nonlocal err, result
                try:
                    result = gateway.execute_safe(ctx, domain="analysis", task="Describe sales data")
                except BaseException as e:
                    err = e

            t = run_in_background(worker, name="calc-delegate-uno-bool", dedicated=True)
            t.join(timeout=5.0)
    finally:
        tg.GUARD_ON = was_guard
        session.close()

    assert err is None, f"UNO touch from worker: {err}"
    assert result is not None and result.get("status") == "incomplete"
    mock_get_calc_context.assert_called_once()
    instructions = smol_agent_mocks.agent_class.call_args.kwargs["instructions"]
    assert "[SPREADSHEET CONTEXT]" in instructions


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.doc.specialized_base.format_shapes_canvas_context")
def test_writer_delegate_marshals_shapes_canvas_to_main_thread(
    mock_format_canvas,
    mock_execute_on_main,
    smol_agent_mocks,
):
    mock_format_canvas.return_value = " Document canvas (Writer): page style 'Standard'; paper 210.0 x 297.0 mm"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(_DummyShapeToolRegistered(), DelegateToSubagent())

    gateway = registry.get("delegate_to_subagent")
    result = gateway.execute_safe(ctx, domain="shapes", task="Add a rectangle")

    assert result["status"] == "incomplete"
    mock_format_canvas.assert_called_once_with(ctx.doc)
    instructions = smol_agent_mocks.agent_class.call_args.kwargs["instructions"]
    assert "Document canvas (Writer)" in instructions


def test_writer_delegate_marshals_get_tools_to_main_thread(smol_agent_mocks):
    session = start_uno_thread_safety_session()
    was_guard = tg.GUARD_ON
    tg.GUARD_ON = True
    err: BaseException | None = None
    result: dict | None = None
    try:
        raw_doc = MagicMock()
        raw_doc.supportsService.return_value = True
        # MagicMock bypasses guard_uno(); wrap explicitly.
        proxied_doc = tg._UnoThreadGuardProxy(raw_doc)

        registry, ctx = _mk_ctx(_DummyFootnotesList(), DelegateToSubagent(), doc=proxied_doc)
        ctx.active_domain = None

        gateway = registry.get("delegate_to_subagent")

        def worker():
            nonlocal err, result
            try:
                result = gateway.execute_safe(ctx, domain="footnotes", task="List footnotes")
            except BaseException as exc:
                err = exc

        with patch.object(tg, "_notify_thread_violation"):
            t = run_in_background(worker, name="spec-get-tools", dedicated=True)
            t.join(timeout=5.0)
    finally:
        tg.GUARD_ON = was_guard
        session.close()

    assert err is None, f"UNO touch from worker: {err}"
    assert result is not None and result["status"] == "incomplete"


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.doc.document_research.get_open_documents")
@patch("plugin.embeddings.embeddings_indexer.enqueue_folder_index")
def test_writer_delegate_marshals_document_research_scaffolding(
    mock_enqueue_index,
    mock_get_open_docs,
    mock_execute_on_main,
    smol_agent_mocks,
):
    mock_get_open_docs.return_value = [{"path": "/tmp/a.odt", "url": "file:///tmp/a.odt", "doc_type": "writer", "is_active": True}]
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(_DummyDocResearchTool(), DelegateToSubagent())

    gateway = registry.get("delegate_to_subagent")
    result = gateway.execute_safe(ctx, domain="document_research", task="Find budget figures")

    assert result["status"] == "incomplete"
    mock_enqueue_index.assert_called_once_with(ctx.ctx, ctx.doc)
    # Open-docs context plus list_v1_peers (peer catalog / inner ASK vs REPLY hint),
    # both gathered on the main thread with get_tools.
    assert mock_get_open_docs.call_count >= 1
    mock_get_open_docs.assert_called_with(ctx.ctx, ctx.doc)
    instructions = smol_agent_mocks.agent_class.call_args.kwargs["instructions"]
    assert "[OPEN DOCUMENTS CONTEXT]" in instructions
    assert "/tmp/a.odt" in instructions


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.doc.document_research.get_open_documents")
@patch("plugin.embeddings.embeddings_indexer.enqueue_folder_index")
def test_writer_delegate_disposed_open_documents_reports_document_disposed(
    mock_enqueue_index,
    mock_get_open_docs,
    mock_execute_on_main,
    smol_agent_mocks,
):
    mock_get_open_docs.side_effect = DocumentDisposedError("doc closed")
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(_DummyDocResearchTool(), DelegateToSubagent())

    gateway = registry.get("delegate_to_subagent")
    assert gateway is not None
    result = gateway.execute_safe(ctx, domain="document_research", task="Find budget figures")

    assert result["status"] == "error"
    assert result["code"] == "DOCUMENT_DISPOSED"


_PEER_HINT_PEERS = [{"name": "Budget.ods", "uid": "u2", "url": "", "type": "calc"}]


def _list_v1_peers_touching_runtime_uid(uno_ctx, self_doc):
    """Stand-in for list_v1_peers that reproduces the #673 UNO touch."""
    get_runtime_uid(self_doc)
    return list(_PEER_HINT_PEERS)


def test_document_research_hint_off_main_does_not_touch_runtime_uid():
    """Regression: get_peer_inner_choice_block called getRuntimeUID on the specialize worker."""
    session = start_uno_thread_safety_session()
    was_guard = tg.GUARD_ON
    tg.GUARD_ON = True
    err: BaseException | None = None
    hint: str | None = None
    inner: str | None = None
    try:
        raw_doc = MagicMock()
        raw_doc.getRuntimeUID.return_value = "uid-self"
        doc = session.make_mock(raw_doc, name="writer-doc")
        uno_ctx = MagicMock()

        def worker():
            nonlocal err, hint, inner
            try:
                with patch(
                    "plugin.doc.peer_message.list_v1_peers",
                    side_effect=_list_v1_peers_touching_runtime_uid,
                ):
                    hint = get_document_research_workflow_hint(uno_ctx, doc)
                    inner = get_peer_inner_choice_block(uno_ctx, doc)
            except BaseException as e:
                err = e

        t = run_in_background(
            worker, name="tool-async-delegate_to_subagent", dedicated=True
        )
        t.join(timeout=5.0)
    finally:
        tg.GUARD_ON = was_guard
        session.close()

    assert err is None, f"UNO touch from worker: {err}"
    assert inner and inner in hint


@patch("plugin.doc.document_research.get_open_documents")
@patch("plugin.embeddings.embeddings_indexer.enqueue_folder_index")
def test_document_research_delegate_off_main_does_not_touch_runtime_uid(
    mock_enqueue_index,
    mock_get_open_docs,
    smol_agent_mocks,
):
    """Regression: specialized execute built the #673 peer catalog on the async worker.

    Writer/Calc/Draw gateways share DelegateToSubagent.execute.
    """
    mock_get_open_docs.return_value = []

    session = start_uno_thread_safety_session()
    was_guard = tg.GUARD_ON
    tg.GUARD_ON = True
    err: BaseException | None = None
    result: dict | None = None
    try:
        raw_doc = MagicMock()
        raw_doc.supportsService.return_value = True
        raw_doc.getRuntimeUID.return_value = "uid-self"
        proxied_doc = tg._UnoThreadGuardProxy(raw_doc)

        registry, ctx = _mk_ctx(
            _DummyDocResearchTool(),
            SendPeerWork(),
            SendPeerResult(),
            DelegateToSubagent(),
            doc=proxied_doc,
        )
        ctx.active_domain = None

        gateway = registry.get("delegate_to_subagent")
        with patch.object(tg, "_notify_thread_violation"):
            with patch(
                "plugin.doc.peer_message.list_v1_peers",
                side_effect=_list_v1_peers_touching_runtime_uid,
            ):

                def worker():
                    nonlocal err, result
                    try:
                        result = gateway.execute_safe(
                            ctx, domain="document_research", task="Get Q4 from the open budget"
                        )
                    except BaseException as e:
                        err = e

                t = run_in_background(
                    worker,
                    name="tool-async-delegate_to_subagent",
                    dedicated=True,
                )
                t.join(timeout=5.0)
    finally:
        tg.GUARD_ON = was_guard
        session.close()

    assert err is None, f"UNO touch from worker: {err}"
    assert result is not None and result.get("status") == "incomplete"
    smol_tools = smol_agent_mocks.agent_class.call_args.kwargs.get("tools", [])
    names = {t.name for t in smol_tools}
    assert "peer_send_work" in names
    assert "peer_send_result" in names
    mock_enqueue_index.assert_called_once()


def test_writer_footnotes_list_runs_uno_only_when_current():
    """Regression: footnote_list touches doc UNO; sub-agent worker must marshal before execute."""
    session = start_uno_thread_safety_session()
    try:
        raw_doc = MagicMock()
        raw_doc.supportsService.return_value = True
        raw_doc.getRedlines.return_value.hasElements.return_value = False
        notes = MagicMock()
        notes.getCount.return_value = 0
        raw_doc.getFootnotes.return_value = notes
        doc = session.make_mock(raw_doc, name="writer-doc")

        tool = FootnotesList()
        tctx = ToolContext(doc=doc, ctx=MagicMock(), doc_type="writer", services=MagicMock(), caller="test")
        adapter = SmolToolAdapter(tool, tctx, safe=True, inputs_style="specialized")
        err: AssertionError | None = None
        result: dict | None = None

        def worker():
            nonlocal err, result
            try:
                result = adapter.forward(note="footnote")
            except AssertionError as e:
                err = e

        t = run_in_background(worker, name="spec-footnotes", dedicated=True)
        t.join(timeout=3.0)
        assert err is None, f"direct UNO from worker: {err}"
        assert result is not None and result.get("status") == "ok"
    finally:
        session.close()


def test_calc_list_sheets_runs_uno_only_when_current():
    """Regression: sheet_list touches doc UNO; sub-agent worker must marshal before execute."""
    session = start_uno_thread_safety_session()
    try:
        raw_sheet = MagicMock()
        raw_sheet.getName.return_value = "Sheet1"
        raw_sheets = MagicMock()
        raw_sheets.getCount.return_value = 1
        raw_sheets.getByIndex.return_value = raw_sheet
        raw_sheets.getElementNames.return_value = ("Sheet1",)
        list_sheet = MagicMock()
        list_sheet.isProtected.return_value = False
        list_sheet.getPropertyValue.return_value = True
        raw_sheets.getByName.return_value = list_sheet
        raw_doc = MagicMock()
        raw_doc.supportsService.return_value = True
        raw_doc.getSheets.return_value = raw_sheets
        doc = session.make_mock(raw_doc, name="calc-doc")

        tool = ListSheets()
        tctx = ToolContext(doc=doc, ctx=MagicMock(), doc_type="calc", services=MagicMock(), caller="test")
        adapter = SmolToolAdapter(tool, tctx, safe=True, inputs_style="specialized")
        err: AssertionError | None = None
        result: dict | None = None

        def worker():
            nonlocal err, result
            try:
                result = adapter.forward()
            except AssertionError as e:
                err = e

        t = run_in_background(worker, name="spec-list-sheets", dedicated=True)
        t.join(timeout=3.0)
        assert err is None, f"direct UNO from worker: {err}"
        assert result is not None and result.get("status") == "ok"
        assert result.get("result") == [{"name": "Sheet1", "protected": False, "visible": True}]
    finally:
        session.close()


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_sheets_delegate_forwards_create_instruction_to_outer(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    """Outer hop payload gets web-research-style `instruction` after sheet_create succeeds."""
    from plugin.calc.sheets import CreateSheet
    from plugin.framework.prompts import SHEETS_CREATED_NOT_POPULATED_INSTRUCTION

    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(CreateSheet(), DelegateToSubagent(), doc_type="calc")
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    sheets.getCount.return_value = 1
    ctx.doc.getSheets.return_value = sheets

    def fake_run_inner(inner_ctx, smol_tools, **kwargs):
        del inner_ctx, kwargs
        adapter = next(t for t in smol_tools if t.name == "sheet_create")
        adapter(sheet="Q1 Actuals")
        return {
            "status": "ok",
            "finished": True,
            "answer": "Created Q1 Actuals",
            "message": "Specialized task complete.",
        }

    gateway = registry.get("delegate_to_subagent")
    with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
        result = gateway.execute_safe(ctx, domain="sheets", task="Create a sheet named Q1 Actuals")

    assert result["status"] == "ok"
    assert result["instruction"] == SHEETS_CREATED_NOT_POPULATED_INSTRUCTION


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_sheets_delegate_write_range_gates_instruction(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    """Successful write_range suppresses the not-populated instruction; a failed one keeps it."""
    from plugin.calc.cells import WriteCellRange
    from plugin.calc.sheets import CreateSheet
    from plugin.framework.prompts import SHEETS_CREATED_NOT_POPULATED_INSTRUCTION

    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    for write_result, expect_instruction in (
        ({"status": "ok", "message": "Wrote 12 cells to 'Q1'.A1:C4"}, False),
        ({"status": "error", "message": "Copy failed", "code": "TOOL_EXECUTION_ERROR"}, True),
    ):
        registry, ctx = _mk_ctx(CreateSheet(), WriteCellRange(), DelegateToSubagent(), doc_type="calc")
        sheets = MagicMock()
        sheets.hasByName.return_value = False
        sheets.getCount.return_value = 1
        ctx.doc.getSheets.return_value = sheets

        def fake_run_inner(inner_ctx, smol_tools, _res=write_result, **kwargs):
            del inner_ctx, kwargs
            create = next(t for t in smol_tools if t.name == "sheet_create")
            create(sheet="Q1")
            write = next(t for t in smol_tools if t.name == "write_range")
            with patch.object(WriteCellRange, "execute", return_value=_res):
                write(range="'Q1'.A1", source="Sheet1.A1:C4")
            return {
                "status": "ok",
                "finished": True,
                "answer": "Handled Q1",
                "message": "Specialized task complete.",
            }

        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
            result = registry.get("delegate_to_subagent").execute_safe(
                ctx, domain="sheets", task="Create Q1 and copy Sheet1.A1:C4 onto it"
            )

        if expect_instruction:
            assert result["instruction"] == SHEETS_CREATED_NOT_POPULATED_INSTRUCTION
        else:
            assert result["status"] == "ok"
            assert "instruction" not in result


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_sheets_delegate_error_create_omits_instruction(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    """Failed sheet_create does not attach the not-populated instruction."""
    from plugin.calc.sheets import CreateSheet
    from plugin.contrib.smolagents.memory import ToolCall

    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(CreateSheet(), DelegateToSubagent(), doc_type="calc")
    sheets = MagicMock()
    sheets.getElementNames.return_value = ("Sheet1",)
    ctx.doc.getSheets.return_value = sheets

    def fake_run_inner(inner_ctx, smol_tools, tool_call_handler=None, **kwargs):
        del inner_ctx, kwargs
        if tool_call_handler:
            tool_call_handler(ToolCall(name="sheet_create", arguments={"sheet": "Sheet1"}, id="1"))
        adapter = next(t for t in smol_tools if t.name == "sheet_create")
        adapter(sheet="Sheet1")
        return {
            "status": "ok",
            "finished": True,
            "answer": "Done",
            "message": "Done.",
        }

    gateway = registry.get("delegate_to_subagent")
    with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
        result = gateway.execute_safe(ctx, domain="sheets", task="Create Sheet1")

    assert result["status"] == "error"
    assert "instruction" not in result


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_sheets_delegate_unrun_create_omits_instruction(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    """Pre-execution tool_call_handler for sheet_create alone does not attach instruction."""
    from plugin.calc.sheets import CreateSheet
    from plugin.contrib.smolagents.memory import ToolCall

    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(CreateSheet(), DelegateToSubagent(), doc_type="calc")

    def fake_run_inner(inner_ctx, smol_tools, tool_call_handler=None, **kwargs):
        del inner_ctx, smol_tools, kwargs
        if tool_call_handler:
            tool_call_handler(ToolCall(name="sheet_create", arguments={"sheet": "Q1 Actuals"}, id="1"))
        return {
            "status": "ok",
            "finished": True,
            "answer": "Done",
            "message": "Done.",
        }

    gateway = registry.get("delegate_to_subagent")
    with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
        result = gateway.execute_safe(ctx, domain="sheets", task="Create Q1 Actuals")

    assert result["status"] == "ok"
    assert "instruction" not in result


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_calc_sheets_delegate_finish_text_without_create_omits_instruction(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    """Finish text mentioning 'new sheet named' or 'no cells copied' does not attach instruction."""
    from plugin.calc.sheets import CreateSheet

    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(CreateSheet(), DelegateToSubagent(), doc_type="calc")

    def fake_run_inner(inner_ctx, smol_tools, **kwargs):
        del inner_ctx, smol_tools, kwargs
        return {
            "status": "ok",
            "finished": True,
            "answer": "A new sheet named 'X' could not be created; no cells copied.",
            "message": "Specialized task complete.",
        }

    gateway = registry.get("delegate_to_subagent")
    with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
        result = gateway.execute_safe(ctx, domain="sheets", task="Create sheet X")

    assert result["status"] == "ok"
    assert "instruction" not in result


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.calc.analyzer.get_calc_context_for_chat")
def test_delegate_forwards_first_inner_instruction(
    mock_get_calc_context,
    mock_execute_on_main,
    smol_agent_mocks,
):
    """When two inner tool results carry `instruction`, the first one is forwarded."""
    from plugin.calc.sheets import CreateSheet
    from plugin.framework.prompts import SHEETS_CREATED_NOT_POPULATED_INSTRUCTION

    mock_get_calc_context.return_value = "Sheets: Sheet1\nActive Sheet: Sheet1"
    mock_execute_on_main.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    registry, ctx = _mk_ctx(CreateSheet(), DelegateToSubagent(), doc_type="calc")
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    sheets.getCount.return_value = 1
    ctx.doc.getSheets.return_value = sheets

    def fake_run_inner(inner_ctx, smol_tools, **kwargs):
        del inner_ctx, kwargs
        create_adapter = next(t for t in smol_tools if t.name == "sheet_create")
        create_adapter(sheet="First")
        with patch.object(CreateSheet, "execute", return_value={"status": "ok", "instruction": "second instruction"}):
            create_adapter(sheet="Second")
        return {
            "status": "ok",
            "finished": True,
            "answer": "Done",
            "message": "Done.",
        }

    gateway = registry.get("delegate_to_subagent")
    with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
        result = gateway.execute_safe(ctx, domain="sheets", task="Create sheets")

    assert result["status"] == "ok"
    assert result["instruction"] == SHEETS_CREATED_NOT_POPULATED_INSTRUCTION


def test_outer_turn_is_peer_work_probe_failure_returns_false():
    """When _probe raises (e.g. CancelledError with empty str), fail closed to False."""
    from plugin.doc.specialized_base import _outer_turn_is_peer_work

    class EmptyMessageError(Exception):
        def __str__(self):
            return ""

    with patch("plugin.framework.queue_executor.main.call", side_effect=EmptyMessageError):
        res = _outer_turn_is_peer_work(MagicMock())

    assert res is False


def test_outer_turn_is_peer_work_active_query_text_returns_true():
    from plugin.doc.specialized_base import _outer_turn_is_peer_work
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    ctx = MagicMock()
    doc = MagicMock()
    ctx.doc = doc

    panel = MagicMock()
    listener = MagicMock()
    panel.send_listener = listener
    turn = begin_send_turn(listener)
    turn.active_query_text = "[Peer work from: writer_uid] Please format table"

    with patch("plugin.doc.specialized_base.get_runtime_uid", return_value="doc_uid_123"), \
         patch("plugin.doc.specialized_base.get_live_panel", return_value=panel), \
         patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()):
        res = _outer_turn_is_peer_work(ctx)

    assert res is True
