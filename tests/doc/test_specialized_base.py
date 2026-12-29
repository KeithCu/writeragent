# WriterAgent - AI Writing Assistant for LibreOffice
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for DelegateToSubagent (domain validation, mutation lock, registry exposure) and dummy-tool fixtures."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc.specialized_base import DelegateToSubagent
from plugin.framework.tool import ToolContext


@pytest.fixture
def writer_gateway() -> DelegateToSubagent:
    return DelegateToSubagent()


@pytest.fixture
def mock_ctx() -> ToolContext:
    ctx = MagicMock(spec=ToolContext)
    ctx.ctx = MagicMock()
    ctx.services = MagicMock()
    ctx.doc = MagicMock()
    return ctx


def test_requires_document_lock_non_str_domain(writer_gateway: DelegateToSubagent) -> None:
    """Non-string domain values must safely default to requiring document lock without TypeError."""
    # Dict domain (unhashable)
    assert writer_gateway.requires_document_lock({"domain": {"nested": "value"}}) is True

    # List domain (unhashable)
    assert writer_gateway.requires_document_lock({"domain": ["tables", "shapes"]}) is True

    # Int domain
    assert writer_gateway.requires_document_lock({"domain": 42}) is True

    # None domain
    assert writer_gateway.requires_document_lock({"domain": None}) is True

    # JSON string containing a dict domain
    assert writer_gateway.requires_document_lock('{"domain": {"nested": "value"}}') is True

    # Empty / None arguments
    assert writer_gateway.requires_document_lock(None) is True
    assert writer_gateway.requires_document_lock({}) is True


def test_requires_document_lock_string_domains(writer_gateway: DelegateToSubagent) -> None:
    """Read-only string domains skip lock; mutating string domains and vision require lock."""
    # Read-only domains do not require document lock
    assert writer_gateway.requires_document_lock({"domain": "document_research"}) is False
    assert writer_gateway.requires_document_lock({"domain": "mcp"}) is False
    assert writer_gateway.requires_document_lock({"domain": "web_research"}) is False

    # Vision requires lock even though listed in READ_ONLY_DOMAINS
    assert writer_gateway.requires_document_lock({"domain": "vision"}) is True

    # Mutating domains require lock
    assert writer_gateway.requires_document_lock({"domain": "tables"}) is True
    assert writer_gateway.requires_document_lock({"domain": "shapes"}) is True


def test_execute_non_str_domain_returns_error(
    writer_gateway: DelegateToSubagent, mock_ctx: ToolContext
) -> None:
    """Executing with a non-string domain must return the invalid-domain error instead of raising TypeError."""
    result = writer_gateway.execute(mock_ctx, domain={"foo": "bar"}, task="analyze")
    assert result["status"] == "error"
    assert "No specialized tools found for domain" in result["message"]
    assert "foo" in result["message"]

    list_result = writer_gateway.execute(mock_ctx, domain=["invalid"], task="analyze")
    assert list_result["status"] == "error"
    assert "No specialized tools found for domain" in list_result["message"]


def test_delegate_status_workflow_finished_ok(
    writer_gateway: DelegateToSubagent,
) -> None:
    """Discussion #2029: Finish dict with no inner errors stays status: 'ok'."""

    ctx = _structural_registry(writer_gateway)
    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent") as mock_run_inner:
            mock_run_inner.return_value = {
                "status": "ok",
                "finished": True,
                "answer": "Navigated to page 3",
                "message": "Specialized task complete.",
            }
            result = writer_gateway.execute(ctx, domain="structural", task="Go to page 3")

    assert result["status"] == "ok"
    assert result["answer"] == "Navigated to page 3"
    assert "shapes_created" not in result
    from plugin.framework.prompts import DELEGATE_ANCHOR_RULE, WRITER_REVIEW_MODES_RULES, WRITER_REVIEW_MODES_SHORT
    instructions = mock_run_inner.call_args.kwargs["instructions"]
    assert DELEGATE_ANCHOR_RULE in instructions
    assert WRITER_REVIEW_MODES_SHORT in instructions
    assert WRITER_REVIEW_MODES_RULES not in instructions


def test_delegate_status_inner_tool_error(
    writer_gateway: DelegateToSubagent,
) -> None:
    """Discussion #2029: Inner tool error becomes status: 'error', code SPECIALIZED_TOOL_ERROR."""
    from plugin.writer.specialized_base import ToolWriterStructuralBase

    class _FailingStructuralTool(ToolWriterStructuralBase):
        name = "failing_structural_tool"
        description = "A failing structural tool."
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kw):
            return {"status": "error", "message": "Failed to read page objects"}

    ctx = _structural_registry(writer_gateway, tool=_FailingStructuralTool())

    def fake_run_inner(ctx, tools, **kwargs):
        tool_map = {t.name: t for t in tools}
        tool_map["failing_structural_tool"]()
        return tool_map["workflow_finished"](answer="Final attempted answer")

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
            result = writer_gateway.execute(ctx, domain="structural", task="Inspect page")

    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"
    # Discussion #2268: the finish answer is delivered once, in answer only.
    assert result["message"] == "Failed to read page objects"
    assert result["error"] == "Failed to read page objects"
    assert result["answer"] == "Final attempted answer"
    assert result["tool_errors"] == [{"tool": "failing_structural_tool", "message": "Failed to read page objects"}]


def test_delegate_unstarted_call_is_error(
    writer_gateway: DelegateToSubagent,
) -> None:
    """An inner tool call that raises before running (e.g. marshal TimeoutError) fails the delegation."""

    ctx = _structural_registry(writer_gateway)

    import functools

    def _call_target(fn):
        # Mutating inner tools hop through track_tool_undo, which wraps the partial.
        while True:
            wrapped = getattr(fn, "__wrapped__", None)
            if wrapped is not None:
                fn = wrapped
                continue
            if isinstance(fn, functools.partial):
                fn = fn.func
                continue
            return fn

    def _call(fn, *a, **kw):
        target = _call_target(fn)
        if getattr(getattr(target, "__self__", None), "name", None) == "dummy_structural_tool":
            raise TimeoutError("Main thread busy")
        return fn(*a, **kw)

    def fake_run_inner(ctx, tools, **kwargs):
        tool_map = {t.name: t for t in tools}
        with pytest.raises(TimeoutError):
            tool_map["dummy_structural_tool"]()
        return tool_map["workflow_finished"](answer="Finished anyway")

    with patch("plugin.framework.queue_executor.main.call", side_effect=_call):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
            result = writer_gateway.execute(ctx, domain="structural", task="Inspect page")

    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"


def test_delegate_status_incomplete_no_finish_no_tool_error(
    writer_gateway: DelegateToSubagent,
) -> None:
    """Discussion #2029: No finish tool call and no tool error becomes status: 'incomplete'."""

    ctx = _structural_registry(writer_gateway)
    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", return_value="I searched but could not find the heading."):
            result = writer_gateway.execute(ctx, domain="structural", task="Find heading")

    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "I searched but could not find the heading."


def _structural_registry(writer_gateway: DelegateToSubagent, tool: Any = None) -> MagicMock:
    from plugin.writer.specialized_base import SpecializedWorkflowFinished, ToolWriterStructuralBase

    class _DummyStructuralTool(ToolWriterStructuralBase):
        name = "dummy_structural_tool"
        description = "A dummy structural tool."
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kw):
            return {"status": "ok"}

    reg = ToolRegistry(services={})
    reg.register(tool if tool is not None else _DummyStructuralTool())
    reg.register(SpecializedWorkflowFinished())
    reg.register(writer_gateway)

    ctx = MagicMock(spec=ToolContext)
    ctx.ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.services = {"tools": reg}
    ctx.stop_checker = lambda: False
    return ctx


@pytest.mark.parametrize("finish_reason", ("length", "content_filter"))
def test_delegate_truncated_reply_is_incomplete_not_finished(
    writer_gateway: DelegateToSubagent,
    finish_reason: str,
) -> None:
    """Discussion #2262: a plain-text reply cut off by finish_reason=length or content_filter
    must not become a synthetic workflow_finished call; the delegate reports incomplete
    with the partial text."""

    from plugin.chatbot.smol_agent import WriterAgentSmolModel

    partial = "I'll now build the final JSON delivery with both original returns"
    client = MagicMock()
    client.config = {"model": "test/local"}
    client.request_with_tools.return_value = {
        "content": partial,
        "tool_calls": None,
        "finish_reason": finish_reason,
        "images": None,
        "usage": {"prompt_tokens": 10, "completion_tokens": 16384},
    }
    ctx = _structural_registry(writer_gateway)

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.chatbot.smol_agent.create_smol_model", return_value=WriterAgentSmolModel(client, max_tokens=256)), patch("plugin.chatbot.smol_agent.get_config", return_value=5):
            result = writer_gateway.execute(ctx, domain="structural", task="Build the delivery")

    assert client.request_with_tools.call_count == 1
    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == partial
    assert "finished" not in result
    assert "result" not in result
    assert json.dumps(result).count(partial) == 1


def _tool_call_then_fail_client(*tool_names: str) -> MagicMock:
    """Scripted client: one tool call per name, then the wrap-up request raises."""
    client = MagicMock()
    client.config = {"model": "test/local"}
    remaining = list(tool_names)

    def _request(*_a: Any, **_k: Any) -> dict[str, Any]:
        if remaining:
            name = remaining.pop(0)
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": name,
                        "type": "function",
                        "function": {"name": name, "arguments": "{}"},
                    }
                ],
                "finish_reason": "tool_calls",
                "images": None,
                "usage": {},
            }
        raise RuntimeError("HTTP 503 from provider")

    client.request_with_tools.side_effect = _request
    return client


def test_delegate_failed_final_request_after_landed_edit_is_incomplete(
    writer_gateway: DelegateToSubagent,
) -> None:
    """A wrap-up 503 after a landed edit is incomplete and still reports edits and domains."""
    from plugin.chatbot.smol_agent import WriterAgentSmolModel
    from plugin.writer.specialized_base import ToolWriterStructuralBase

    class _MutatingStructuralTool(ToolWriterStructuralBase):
        name = "mutating_structural_tool"
        description = "A mutating structural tool."
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kw):
            return {"status": "ok"}

    ctx = _structural_registry(writer_gateway, tool=_MutatingStructuralTool())
    client = _tool_call_then_fail_client("mutating_structural_tool")

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.chatbot.smol_agent.create_smol_model", return_value=WriterAgentSmolModel(client, max_tokens=256)), patch("plugin.chatbot.smol_agent.get_config", return_value=1):
            result = writer_gateway.execute(ctx, domain="structural", task="Edit heading")

    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["edits"] == {"mutating_structural_tool": 1}
    assert result["domains"] == ["structural"]
    assert "HTTP 503 from provider" in result["message"]


def test_delegate_failed_final_request_keeps_unrecovered_tool_errors(
    writer_gateway: DelegateToSubagent,
) -> None:
    """A wrap-up 503 after a landed edit and a failed edit still reports tool_errors."""
    from plugin.chatbot.smol_agent import WriterAgentSmolModel
    from plugin.writer.specialized_base import ToolWriterStructuralBase

    class _OkEdit(ToolWriterStructuralBase):
        name = "edit_ok"
        description = "A mutating structural tool."
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kw):
            return {"status": "ok"}

    class _BadEdit(ToolWriterStructuralBase):
        name = "edit_bad"
        description = "A mutating structural tool that fails."
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kw):
            return {"status": "error", "message": "Heading 'Terms' not found"}

    ctx = _structural_registry(writer_gateway, tool=_OkEdit())
    ctx.services["tools"].register(_BadEdit())
    client = _tool_call_then_fail_client("edit_ok", "edit_bad")

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.chatbot.smol_agent.create_smol_model", return_value=WriterAgentSmolModel(client, max_tokens=256)), patch("plugin.chatbot.smol_agent.get_config", return_value=2):
            result = writer_gateway.execute(ctx, domain="structural", task="Edit headings")

    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"
    assert result["edits"] == {"edit_ok": 1}
    assert result["tool_errors"] == [{"tool": "edit_bad", "message": "Heading 'Terms' not found"}]
    assert "Heading 'Terms' not found" in result["message"]


def test_delegate_plain_text_answer_appears_once(
    writer_gateway: DelegateToSubagent,
) -> None:
    """Discussion #2262: a plain-text return (no finish call) is carried once, on message."""

    text = "PLAIN-" + "y" * 5000
    ctx = _structural_registry(writer_gateway)

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", return_value=text):
            result = writer_gateway.execute(ctx, domain="structural", task="Summarize headings")

    assert result["status"] == "incomplete"
    assert result["message"] == text
    assert "result" not in result
    assert json.dumps(result).count("PLAIN-") == 1


def test_delegate_finished_payload_does_not_duplicate_answer(
    writer_gateway: DelegateToSubagent,
) -> None:
    """Discussion #2262: the finish answer is sent once, not copied again into ``result``."""

    answer = "ENTRY-" + "x" * 5000
    ctx = _structural_registry(writer_gateway)

    def fake_run_inner(ctx, tools, **kwargs):
        tool_map = {t.name: t for t in tools}
        tool_map["dummy_structural_tool"]()
        return tool_map["workflow_finished"](answer=answer)

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
            result = writer_gateway.execute(ctx, domain="structural", task="Deliver entries")

    assert result["status"] == "ok"
    assert result["finished"] is True
    assert result["answer"] == answer
    assert result["domains"] == ["structural"]
    assert "result" not in result
    assert json.dumps(result).count("ENTRY-") == 1


def test_delegate_user_stop_keeps_code_and_reports_no_edits(
    writer_gateway: DelegateToSubagent,
) -> None:
    """User-stop error keeps status, code, and error text, and reports empty edits plus note."""
    from plugin.doc.specialized_catalog import NO_EDIT_TOOL_NOTE

    ctx = _structural_registry(writer_gateway)
    stopped = {"status": "error", "error": "Task stopped by user.", "code": "USER_STOPPED"}
    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", return_value=stopped):
            result = writer_gateway.execute(ctx, domain="structural", task="Find heading")

    assert result["status"] == "error"
    assert result["code"] == "USER_STOPPED"
    assert result["error"] == "Task stopped by user."
    assert result["edits"] == {}
    assert result["note"] == NO_EDIT_TOOL_NOTE


def test_delegate_user_stop_reports_landed_edits(
    writer_gateway: DelegateToSubagent,
) -> None:
    """A mutating tool call that landed before user stop is counted in edits without NO_EDIT_TOOL_NOTE."""
    from plugin.writer.specialized_base import ToolWriterStructuralBase

    class _MutatingStructuralTool(ToolWriterStructuralBase):
        name = "mutating_structural_tool"
        description = "A mutating structural tool."
        parameters = {"type": "object", "properties": {}}

        def detects_mutation(self, arguments=None) -> bool:
            return True

        def execute(self, ctx, **kw):
            return {"status": "ok"}

    ctx = _structural_registry(writer_gateway, tool=_MutatingStructuralTool())

    def _run_inner(_ctx, smol_tools, **_kw):
        by_name = {t.name: t for t in smol_tools}
        by_name["mutating_structural_tool"].forward()
        return {"status": "error", "code": "USER_STOPPED", "message": "Task stopped by user."}

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=_run_inner):
            result = writer_gateway.execute(ctx, domain="structural", task="Edit heading")

    assert result["status"] == "error"
    assert result["code"] == "USER_STOPPED"
    assert result["message"] == "Task stopped by user."
    assert result["edits"] == {"mutating_structural_tool": 1}
    assert "note" not in result


def test_gateway_enum_is_sorted_and_unique(writer_gateway: DelegateToSubagent) -> None:
    params = writer_gateway.get_parameters()
    assert params is not None
    enum = params["properties"]["domain"]["enum"]
    assert enum == sorted(enum)
    assert len(enum) == len(set(enum))


def test_gateway_agent_label_prefers_doc_type_over_services() -> None:
    from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE

    gw = DelegateToSubagent()
    assert gw.agent_label_for(doc_type="writer", uno_services=frozenset({CALC_DOCUMENT_SERVICE})) == "Writer"
    assert gw.agent_label_for(uno_services=frozenset({CALC_DOCUMENT_SERVICE})) == "Calc"


def test_domain_declared_after_gateway_creation_is_accepted() -> None:
    import gc
    from typing import ClassVar
    from plugin.draw.base import DRAW_AND_IMPRESS, ToolDrawSpecialBase
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE

    gw = DelegateToSubagent()

    class _Late(ToolDrawSpecialBase):
        specialized_domain: ClassVar[str | None] = "zz_late"
        specialized_domain_description: ClassVar[str | None] = "Late domain."
        uno_services = DRAW_AND_IMPRESS

    svcs = frozenset({DRAW_DOCUMENT_SERVICE})
    try:
        ok, err = gw.validate({"domain": "zz_late", "task": "x"}, doc_type="draw")
        assert ok, err
        assert "zz_late" in gw.domains_for_services(svcs)
        assert "zz_late: Late domain." in (gw.description_for_services(svcs) or "")
        assert not gw.validate({"domain": "zz_late", "task": "x"}, doc_type="calc")[0]
    finally:
        # __subclasses__ holds weak references; the class is in a reference cycle until collected.
        del _Late
        gc.collect()
    assert "zz_late" not in gw.domains_for_services(svcs)


def test_delegate_finish_only_stays_ok(
    writer_gateway: DelegateToSubagent,
) -> None:
    from plugin.chatbot.tool_loop_actions import format_delegate_result_chat_line
    from plugin.doc.specialized_catalog import NO_EDIT_TOOL_NOTE
    from plugin.writer.specialized_base import ToolWriterDocumentResearchBase

    answer = "All done without tools."

    def fake_run_inner(ctx, tools, **kwargs):
        tool_map = {t.name: t for t in tools}
        return tool_map["workflow_finished"](answer=answer)

    # finish-only on an editing domain -> status "ok", finished true, answer kept, note == NO_EDIT_TOOL_NOTE
    ctx_edit = _structural_registry(writer_gateway)

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
            result_edit = writer_gateway.execute(ctx_edit, domain="structural", task="Check headings")

    assert result_edit["status"] == "ok"
    assert result_edit["finished"] is True
    assert result_edit["answer"] == answer
    assert result_edit["message"]
    assert result_edit.get("note") == NO_EDIT_TOOL_NOTE
    chat_line = format_delegate_result_chat_line({"domain": "structural"}, result_edit)
    assert "done" in chat_line

    # finish-only on a read-only domain (document_research) -> status "ok", no note
    class _DummyDocResearchTool(ToolWriterDocumentResearchBase):
        name = "dummy_doc_research_tool"
        description = "A dummy doc research tool."
        parameters = {"type": "object", "properties": {}}

        def execute(self, ctx, **kw):
            return {"status": "ok"}

    ctx_ro = _structural_registry(writer_gateway, tool=_DummyDocResearchTool())

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        # document_research queries embeddings.folder_search_mode, which is unregistered in standalone runs.
        with patch("plugin.embeddings.config.configured_folder_search_mode", return_value="none"):
            with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
                result_ro = writer_gateway.execute(ctx_ro, domain="document_research", task="Search docs")

    assert result_ro["status"] == "ok"
    assert result_ro["finished"] is True
    assert result_ro["answer"] == answer
    assert "note" not in result_ro


def test_delegate_retried_tool_error_is_recovered(
    writer_gateway: DelegateToSubagent,
) -> None:
    from plugin.writer.specialized_base import ToolWriterStructuralBase

    class _RetryingStructuralTool(ToolWriterStructuralBase):
        name = "retrying_structural_tool"
        description = "A retrying structural tool."
        parameters = {"type": "object", "properties": {}}

        def __init__(self) -> None:
            super().__init__()
            self._attempt = 0

        def execute(self, ctx, **kw):
            self._attempt += 1
            if self._attempt == 1:
                return {"status": "error", "message": "First attempt failed"}
            return {"status": "ok"}

    ctx = _structural_registry(writer_gateway, tool=_RetryingStructuralTool())

    def fake_run_inner(ctx, tools, **kwargs):
        tool_map = {t.name: t for t in tools}
        tool_map["retrying_structural_tool"]()
        tool_map["retrying_structural_tool"]()
        return tool_map["workflow_finished"](answer="Succeeded after retry")

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=fake_run_inner):
            result = writer_gateway.execute(ctx, domain="structural", task="Retry inspect")

    assert result["status"] == "ok"
    assert result["finished"] is True
    assert result["recovered_tool_errors"] == ["First attempt failed"]


def test_draw_gateway_enum_narrowed_by_uno_services_not_doc_type_label() -> None:
    """Impress and Draw both carry doc_type "draw"; only PresentationDocument keeps slide domains."""
    import plugin.draw.headers_footers  # noqa: F401
    import plugin.draw.notes  # noqa: F401
    import plugin.draw.comments  # noqa: F401
    import plugin.draw.transitions  # noqa: F401
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE
    from plugin.doc.specialized_base import narrow_delegate_domain_enums
    from plugin.framework.tool_schema import to_mcp_schema, to_openai_schema

    gateway = DelegateToSubagent()
    impress_only = {"headers_footers", "speaker_notes", "slide_transitions", "slide_layouts"}
    params = gateway.get_parameters()
    assert params is not None
    assert impress_only <= set(params["properties"]["domain"]["enum"])

    draw = frozenset({DRAW_DOCUMENT_SERVICE})
    impress = frozenset({DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE})
    assert not impress_only & set(gateway.domains_for_services(draw))
    assert "shapes" in gateway.domains_for_services(draw)
    assert "page_comments" in gateway.domains_for_services(draw)
    assert "page_comments" in gateway.domains_for_services(impress)
    assert "page_comments" not in impress_only
    assert impress_only <= set(gateway.domains_for_services(impress))

    oa = to_openai_schema(gateway, doc_type="draw")
    [draw_oa] = narrow_delegate_domain_enums([oa], [gateway], draw)
    draw_enum = draw_oa["function"]["parameters"]["properties"]["domain"]["enum"]
    assert not impress_only & set(draw_enum)
    draw_oa_desc = draw_oa["function"]["description"]
    for dom in draw_enum:
        assert dom in draw_oa_desc
    for dom in impress_only:
        assert dom not in draw_oa_desc
    [impress_oa] = narrow_delegate_domain_enums([oa], [gateway], impress)
    impress_enum = impress_oa["function"]["parameters"]["properties"]["domain"]["enum"]
    assert impress_only <= set(impress_enum)
    impress_oa_desc = impress_oa["function"]["description"]
    for dom in impress_enum:
        assert dom in impress_oa_desc
    mcp = to_mcp_schema(gateway, doc_type="draw")
    [draw_mcp] = narrow_delegate_domain_enums([mcp], [gateway], draw)
    assert not impress_only & set(draw_mcp["inputSchema"]["properties"]["domain"]["enum"])
    draw_mcp_desc = draw_mcp["inputSchema"]["properties"]["domain"]["description"]
    for dom in impress_only:
        assert dom not in draw_mcp_desc
        assert dom not in draw_mcp["description"]
    [impress_mcp] = narrow_delegate_domain_enums([mcp], [gateway], impress)
    impress_mcp_desc = impress_mcp["inputSchema"]["properties"]["domain"]["description"]
    for dom in impress_only:
        assert dom in impress_mcp_desc
        assert dom in impress_mcp["description"]
    # Unknown services leave the schema alone; narrowing never changes a later get_parameters result.
    assert narrow_delegate_domain_enums([oa], [gateway], None) == [oa]
    assert impress_only <= set((gateway.get_parameters() or {})["properties"]["domain"]["enum"])


def test_delegate_footnotes_hint_reaches_inner_instructions(
    writer_gateway: DelegateToSubagent,
) -> None:
    from plugin.writer.specialized.footnotes import FootnotesList

    class _DummyFootnotesList(FootnotesList):
        def execute(self, ctx, **kwargs):
            return {"status": "ok", "footnotes": [], "endnotes": []}

    reg = ToolRegistry(services={})
    reg.register(_DummyFootnotesList())
    reg.register(SpecializedWorkflowFinished())
    reg.register(writer_gateway)

    ctx = MagicMock(spec=ToolContext)
    ctx.ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.services = {"tools": reg}
    ctx.stop_checker = lambda: False

    mock_run_inner = MagicMock(return_value={"status": "ok", "finished": True, "answer": "done"})

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        with patch("plugin.doc.specialized_base.run_inner_tool_agent", mock_run_inner):
            writer_gateway.execute(ctx, domain="footnotes", task="List footnotes")

    assert mock_run_inner.called
    instructions = mock_run_inner.call_args.kwargs["instructions"]
    assert "insert_after" in instructions


# Dummy specialized tools and fixtures, imported by test_document_research_specialized / test_python_domain_specialized / test_images.
from plugin.calc.base import ToolCalcSpecialBase
from plugin.contrib.smolagents.memory import FinalAnswerStep
from plugin.draw.base import ToolDrawSpecialBase
from plugin.framework.config import get_config as _real_get_config
from plugin.framework.tool import ToolBase, ToolRegistry, _is_specialized_domain_tool
from plugin.writer.specialized_base import (
    SpecializedWorkflowFinished,
    ToolWriterSpecialBase,
)


class DummyTableTool(ToolWriterSpecialBase):
    name = "dummy_table_tool"
    description = "A dummy table tool."
    parameters = None
    specialized_domain = "tables"

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "message": "Table created"}


class DummyShapeTool(ToolWriterSpecialBase):
    name = "dummy_shape_tool"
    description = "A dummy shape tool."
    parameters = {"type": "object", "properties": {}, "required": []}
    specialized_domain = "shapes"

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "message": "ok"}


class DummyCalcSpecialTool(ToolCalcSpecialBase):
    name = "dummy_calc_images_tool"
    description = "A dummy Calc specialized tool."
    parameters = {"type": "object", "properties": {}, "required": []}
    specialized_domain = "images"

    uno_services = ["com.sun.star.sheet.SpreadsheetDocument"]

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "message": "ok"}


# Module-scope inheritance from ToolDrawSpecialBase leaks draw_test_domain into
# __subclasses__() for the whole pytest session and breaks exposure-parity checks.
# DummyDrawSpecialTool inherits ToolBase instead; the dummy_draw_tool fixture
# patches __subclasses__ only for Draw delegation tests and restores on teardown.
class DummyDrawSpecialTool(ToolBase):
    name = "dummy_draw_special_tool"
    description = "A dummy Draw specialized tool."
    parameters = {"type": "object", "properties": {}, "required": []}
    specialized_domain = "draw_test_domain"
    tier = "specialized"
    is_app_specialized_tool = True

    uno_services = ["com.sun.star.drawing.DrawingDocument"]

    def execute(self, ctx, **kwargs):
        return {"status": "ok", "message": "ok"}


ToolDrawSpecialBase.register(DummyDrawSpecialTool)


@pytest.fixture
def dummy_draw_tool(monkeypatch):
    """Temporarily include DummyDrawSpecialTool in ToolDrawSpecialBase subclasses and restore on teardown."""
    orig_subclasses = ToolDrawSpecialBase.__subclasses__
    monkeypatch.setattr(
        ToolDrawSpecialBase,
        "__subclasses__",
        classmethod(lambda cls: [*orig_subclasses(), DummyDrawSpecialTool]),
    )
    yield DummyDrawSpecialTool


@pytest.fixture
def registry():
    r = ToolRegistry(services={})
    r.register(DummyTableTool())
    r.register(DummyShapeTool())
    r.register(SpecializedWorkflowFinished())
    r.register(DelegateToSubagent())
    return r


@pytest.fixture
def registry_ctx(registry):
    ctx = MagicMock()
    ctx.services = {"tools": registry}
    ctx.ctx = MagicMock()
    return ctx


def _mock_get_config_for_sub_agent(key):
    if key == "chat_max_tokens":
        return 2048
    if key in ("chat_max_tool_rounds", "chatbot.max_tool_rounds"):
        return 25
    return _real_get_config(key)


@patch(
    "plugin.chatbot.smol_agent.get_config",
    side_effect=_mock_get_config_for_sub_agent,
)
@patch("plugin.chatbot.smol_agent.get_api_config", create=True)
@patch("plugin.chatbot.smol_agent.WriterAgentToolCallingAgent")
@patch("plugin.chatbot.smol_agent.WriterAgentSmolModel")
@patch("plugin.chatbot.smol_agent.LlmClient")
def test_specialized_delegation_sub_agent_mode(
    mock_llm,
    mock_smol_model,
    mock_agent_class,
    mock_get_api_config,
    _mock_get_config,
    registry,
    registry_ctx,
):
    registry_ctx.ctx = MagicMock()

    mock_agent_instance = MagicMock()

    dummy_final_step = FinalAnswerStep(output="Mocked agent summary")
    mock_agent_instance.run.return_value = [dummy_final_step]

    mock_agent_class.return_value = mock_agent_instance

    gateway_tool = registry.get("delegate_to_subagent")

    registry_ctx.stop_checker = lambda: False

    result = gateway_tool.execute_safe(
        registry_ctx,
        domain="tables",
        task="Create a 3x3 table",
    )

    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "Mocked agent summary"
    assert "result" not in result

    call_args = mock_agent_class.call_args
    assert call_args is not None
    smol_tools = call_args.kwargs.get("tools", [])

    # Sub-agent gets domain tools plus workflow_finished (active_domain registry rules).
    smol_tool_names = [t.name for t in smol_tools]
    assert "dummy_table_tool" in smol_tool_names
    assert "workflow_finished" in smol_tool_names


@patch(
    "plugin.chatbot.smol_agent.get_config",
    side_effect=_mock_get_config_for_sub_agent,
)
@patch("plugin.chatbot.smol_agent.get_api_config", create=True)
@patch("plugin.chatbot.smol_agent.WriterAgentToolCallingAgent")
@patch("plugin.chatbot.smol_agent.WriterAgentSmolModel")
@patch("plugin.chatbot.smol_agent.LlmClient")
def test_shapes_delegation_includes_canvas_in_instructions(
    mock_llm,
    mock_smol_model,
    mock_agent_class,
    mock_get_api_config,
    _mock_get_config,
    registry,
    registry_ctx,
):
    registry_ctx.ctx = MagicMock()

    doc = MagicMock()

    def supports(svc: str) -> bool:
        return svc == "com.sun.star.text.TextDocument"

    doc.supportsService = supports
    doc.getCurrentController.return_value = None
    style = MagicMock()

    def gv(name: str):
        return {
            "Width": 21_000,
            "Height": 29_700,
            "LeftMargin": 2_000,
            "RightMargin": 2_000,
            "TopMargin": 2_500,
            "BottomMargin": 2_500,
            "IsLandscape": False,
        }[name]

    style.getPropertyValue = gv
    page_styles = MagicMock()
    page_styles.hasByName = lambda n: n == "Standard"
    page_styles.getByName = lambda n: style if n == "Standard" else MagicMock()
    families = MagicMock()
    families.getByName = lambda n: page_styles if n == "PageStyles" else MagicMock()
    doc.getStyleFamilies.return_value = families
    registry_ctx.doc = doc

    mock_agent_instance = MagicMock()
    mock_agent_instance.run.return_value = [FinalAnswerStep(output="Shapes done")]
    mock_agent_class.return_value = mock_agent_instance

    gateway_tool = registry.get("delegate_to_subagent")
    registry_ctx.stop_checker = lambda: False

    result = gateway_tool.execute_safe(
        registry_ctx,
        domain="shapes",
        task="Add a rectangle",
    )
    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    instructions = mock_agent_class.call_args.kwargs["instructions"]
    assert "Document canvas (Writer)" in instructions
    assert "21000" in instructions
    smol_tools = mock_agent_class.call_args.kwargs.get("tools", [])
    assert any(t.name == "dummy_shape_tool" for t in smol_tools)


@pytest.mark.parametrize(
    ("doc_type", "service"),
    [
        ("writer", "com.sun.star.text.TextDocument"),
        ("draw", "com.sun.star.drawing.DrawingDocument"),
        ("calc", "com.sun.star.sheet.SpreadsheetDocument"),
    ],
)
def test_shapes_subdomain_hides_upsert_many_only(doc_type: str, service: str) -> None:
    """shapes subdomain omits shape_upsert_many while keeping shape_upsert and shape_delete_many; the Python inner agent still gets all three."""
    from plugin.doc.python_domain_specialized import gather_domain_tools
    from plugin.doc.specialized_base import _gather_domain_tools
    from plugin.draw.shapes import DeleteShapesMany, UpsertShape, UpsertShapesMany

    reg = ToolRegistry(services={})
    reg.register(UpsertShape())
    reg.register(UpsertShapesMany())
    reg.register(DeleteShapesMany())
    reg.register(SpecializedWorkflowFinished())

    doc = MagicMock()
    doc.supportsService = lambda svc, service=service: svc == service
    ctx = ToolContext(
        doc,
        MagicMock(),
        doc_type,
        {"tools": reg},
        uno_services_supported=(service,),
    )

    subdomain_tools = _gather_domain_tools(ctx, "shapes")[0]
    subdomain_names = {t.name for t in subdomain_tools}
    assert "shape_upsert_many" not in subdomain_names
    assert "shape_upsert" in subdomain_names
    assert "shape_delete_many" in subdomain_names

    inner_names = {t.name for t in gather_domain_tools(ctx, ["shapes"])}
    assert {"shape_upsert", "shape_upsert_many", "shape_delete_many"} <= inner_names


def test_is_specialized_domain_tool_helper(dummy_draw_tool):
    t = DummyTableTool()
    assert _is_specialized_domain_tool(t, "tables") is True
    assert _is_specialized_domain_tool(t, "images") is False
    c = DummyCalcSpecialTool()
    assert _is_specialized_domain_tool(c, "images") is True
    d = dummy_draw_tool()
    assert _is_specialized_domain_tool(d, "draw_test_domain") is True


def test_cross_cutting_venv_python_matches_python_domain():
    from plugin.calc.python.venv import RunVenvPythonScript

    r = RunVenvPythonScript()
    assert _is_specialized_domain_tool(r, "python") is True
    assert _is_specialized_domain_tool(r, "tables") is False


def test_run_venv_python_script_in_schemas_for_writer_when_domain_python(registry):
    from plugin.calc.python.venv import RunVenvPythonScript

    registry.register(RunVenvPythonScript())
    mock_writer = MagicMock()

    def supports(svc):
        return svc == "com.sun.star.text.TextDocument"

    mock_writer.supportsService = supports
    schemas = registry.get_schemas("openai", doc=mock_writer, active_domain="python")
    names = [s["function"]["name"] for s in schemas]
    assert "python_run_script" in names
    assert "workflow_finished" in names
    py_schema = next(s for s in schemas if s["function"]["name"] == "python_run_script")
    props = py_schema["function"]["parameters"].get("properties", {})
    assert "code" in props
    assert "data" not in props
    assert "data_range" not in props
    assert "does not inject" in (py_schema["function"]["description"] or "")


def test_active_domain_schemas_include_calc_and_draw(registry, dummy_draw_tool):
    """Calc/Draw specialized tools must appear when active_domain matches."""
    registry.register(DummyCalcSpecialTool())
    registry.register(dummy_draw_tool())

    mock_sheet = MagicMock()

    def supports(svc):
        return svc == "com.sun.star.sheet.SpreadsheetDocument"

    mock_sheet.supportsService = supports

    schemas = registry.get_schemas("openai", doc=mock_sheet, active_domain="images")
    names = [s["function"]["name"] for s in schemas]
    assert "dummy_calc_images_tool" in names
    assert "workflow_finished" in names

    mock_draw = MagicMock()

    def supports_draw(svc):
        return svc == "com.sun.star.drawing.DrawingDocument"

    mock_draw.supportsService = supports_draw

    schemas_d = registry.get_schemas("openai", doc=mock_draw, active_domain="draw_test_domain")
    names_d = [s["function"]["name"] for s in schemas_d]
    assert "dummy_draw_special_tool" in names_d
    assert "workflow_finished" in names_d


@patch(
    "plugin.chatbot.smol_agent.get_config",
    side_effect=_mock_get_config_for_sub_agent,
)
@patch("plugin.chatbot.smol_agent.get_api_config", create=True)
@patch("plugin.chatbot.smol_agent.WriterAgentToolCallingAgent")
@patch("plugin.chatbot.smol_agent.WriterAgentSmolModel")
@patch("plugin.chatbot.smol_agent.LlmClient")
def test_calc_specialized_delegation_sub_agent(
    mock_llm,
    mock_smol_model,
    mock_agent_class,
    mock_get_api_config,
    _mock_get_config,
    registry,
    registry_ctx,
):
    registry.register(DummyCalcSpecialTool())
    registry.register(DelegateToSubagent())

    mock_agent_instance = MagicMock()
    mock_agent_instance.run.return_value = [FinalAnswerStep(output="Calc done")]
    mock_agent_class.return_value = mock_agent_instance

    gateway_tool = registry.get("delegate_to_subagent")
    registry_ctx.stop_checker = lambda: False

    result = gateway_tool.execute_safe(registry_ctx, domain="images", task="Insert image")

    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "Calc done"
    assert "result" not in result

    call_args = mock_agent_class.call_args
    smol_tools = call_args.kwargs.get("tools", [])
    smol_tool_names = [t.name for t in smol_tools]
    assert "dummy_calc_images_tool" in smol_tool_names


@patch(
    "plugin.chatbot.smol_agent.get_config",
    side_effect=_mock_get_config_for_sub_agent,
)
@patch("plugin.chatbot.smol_agent.get_api_config", create=True)
@patch("plugin.chatbot.smol_agent.WriterAgentToolCallingAgent")
@patch("plugin.chatbot.smol_agent.WriterAgentSmolModel")
@patch("plugin.chatbot.smol_agent.LlmClient")
def test_draw_specialized_delegation_sub_agent(
    mock_llm,
    mock_smol_model,
    mock_agent_class,
    mock_get_api_config,
    _mock_get_config,
    registry,
    registry_ctx,
    dummy_draw_tool,
):
    registry.register(dummy_draw_tool())
    registry.register(DelegateToSubagent())

    mock_agent_instance = MagicMock()
    mock_agent_instance.run.return_value = [FinalAnswerStep(output="Draw done")]
    mock_agent_class.return_value = mock_agent_instance

    gateway_tool = registry.get("delegate_to_subagent")
    registry_ctx.stop_checker = lambda: False

    result = gateway_tool.execute_safe(registry_ctx, domain="draw_test_domain", task="Create shape")

    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "Draw done"
    assert "result" not in result

    call_args = mock_agent_class.call_args
    smol_tools = call_args.kwargs.get("tools", [])
    smol_tool_names = [t.name for t in smol_tools]
    assert "dummy_draw_special_tool" in smol_tool_names


@patch("plugin.chatbot.smol_agent.build_toolcalling_agent")
@patch("plugin.chatbot.smol_agent.SmolAgentExecutor")
def test_writer_delegate_python_includes_cross_cutting_venv_tool(mock_executor_cls, mock_build, registry):
    """Writer delegate must pick up Calc-registered ``python_run_script`` (specialized_cross_cutting)."""
    from plugin.calc.python.venv import RunVenvPythonScript

    registry.register(RunVenvPythonScript())

    mock_doc = MagicMock()

    def supports(svc):
        return svc == "com.sun.star.text.TextDocument"

    mock_doc.supportsService = supports

    ctx = MagicMock()
    ctx.services = {"tools": registry}
    ctx.doc = mock_doc
    ctx.doc_type = "writer"
    ctx.ctx = MagicMock()
    ctx.status_callback = None
    ctx.append_thinking_callback = None

    mock_build.return_value = MagicMock()
    mock_exec = MagicMock()
    mock_exec.execute_safe.return_value = "done"
    mock_executor_cls.return_value = mock_exec

    gw = DelegateToSubagent()
    result = gw.execute(ctx, domain="python", task="compute primes")

    assert result["status"] == "incomplete"
    assert result["code"] == "SPECIALIZED_WORKFLOW_INCOMPLETE"
    assert result["message"] == "done"
    assert "result" not in result
    from plugin.framework.prompts import python_specialized_sub_agent_hint

    instructions = mock_build.call_args.kwargs["instructions"]
    assert python_specialized_sub_agent_hint("Writer") in instructions
    tools_passed = mock_build.call_args[0][1]
    names = [t.name for t in tools_passed]
    assert "python_run_script" in names
    assert "workflow_finished" in names


def test_delegate_requires_document_lock_read_only_domains():
    gw = DelegateToSubagent()
    assert gw.requires_document_lock({"domain": "document_research"}) is False
    assert gw.requires_document_lock({"domain": "web_research"}) is False
    assert gw.requires_document_lock('{"domain": "web_research"}') is False
    assert gw.requires_document_lock({"domain": "footnotes"}) is True
    assert gw.requires_document_lock({}) is True


def test_delegate_detects_mutation_read_only_domains(writer_gateway: DelegateToSubagent) -> None:
    assert writer_gateway.detects_mutation({"domain": "web_research"}) is False
    assert writer_gateway.detects_mutation({"domain": "document_research"}) is False
    assert writer_gateway.detects_mutation('{"domain": "web_research"}') is False
    assert writer_gateway.detects_mutation('{"domain": "document_research"}') is False
    assert writer_gateway.detects_mutation({"domain": "tables"}) is True
    assert writer_gateway.detects_mutation({"domain": "vision"}) is True
    assert writer_gateway.detects_mutation(None) is True
    assert writer_gateway.detects_mutation({}) is True
    assert writer_gateway.detects_mutation({"domain": 42}) is True
    assert writer_gateway.detects_mutation({"domain": ["a"]}) is True


@pytest.mark.parametrize("domain", ["web_research", "mcp"])
def test_chat_tier_domain_refused_for_mcp_caller(
    writer_gateway: DelegateToSubagent, mock_ctx: ToolContext, domain: str
) -> None:
    from plugin.chatbot.web_research import WebResearchTool

    mock_ctx.caller = "mcp"
    with patch.object(WebResearchTool, "execute", return_value={"status": "ok"}) as mock_exec:
        res = writer_gateway.execute(mock_ctx, domain=domain, task="anything")
    assert res["status"] == "error"
    assert res["code"] == "DOMAIN_CHAT_ONLY"
    mock_exec.assert_not_called()


@pytest.mark.parametrize("doc_type", ["writer", "calc", "draw"])
def test_prepare_tool_call_hides_chat_tier_domains_from_mcp_valid_options(doc_type: str) -> None:
    from plugin.framework.tool import ToolContext, prepare_tool_call

    gw = DelegateToSubagent()
    mcp_ctx = ToolContext(doc=None, ctx=MagicMock(), doc_type=doc_type, services={}, caller="mcp")
    mcp_call = prepare_tool_call(gw, mcp_ctx, "delegate_to_subagent", {"domain": "bogus", "task": "x"})
    assert mcp_call.error is not None
    mcp_opts = mcp_call.error["message"].split("Valid options: ", 1)[1].split(", ")
    assert "web_research" not in mcp_opts
    assert "mcp" not in mcp_opts

    chat_ctx = ToolContext(doc=None, ctx=MagicMock(), doc_type=doc_type, services={}, caller="chat")
    chat_call = prepare_tool_call(gw, chat_ctx, "delegate_to_subagent", {"domain": "bogus", "task": "x"})
    assert chat_call.error is not None
    chat_opts = chat_call.error["message"].split("Valid options: ", 1)[1].split(", ")
    assert "web_research" in chat_opts
    assert "mcp" in chat_opts


def test_registry_execute_mcp_web_research_returns_domain_chat_only() -> None:
    gw = DelegateToSubagent()
    reg = ToolRegistry(services={})
    reg.register(gw)
    ctx = ToolContext(doc=None, ctx=MagicMock(), doc_type="writer", services={"tools": reg}, caller="mcp")
    res = reg.execute("delegate_to_subagent", ctx, domain="web_research", task="pizza")
    assert res["status"] == "error"
    assert res["code"] == "DOMAIN_CHAT_ONLY"


def test_chat_tier_web_research_allowed_for_chat_caller(
    writer_gateway: DelegateToSubagent, mock_ctx: ToolContext
) -> None:
    from plugin.chatbot.web_research import WebResearchTool

    mock_ctx.caller = "chat"
    with patch.object(WebResearchTool, "execute", return_value={"status": "ok"}) as mock_exec:
        res = writer_gateway.execute(mock_ctx, domain="web_research", task="pizza")
    assert res == {"status": "ok"}
    mock_exec.assert_called_once()


def _fake_upsert_tool() -> Any:
    from plugin.writer.specialized_base import ToolWriterShapeBase

    class _FakeUpsert(ToolWriterShapeBase):
        name = "shape_upsert"
        description = "Fake upsert."
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kw):
            return {"status": "ok", "action": "create", "name": "Box", "page": 0, "index": 0}

    return _FakeUpsert()


def _run_shapes_delegation(
    writer_gateway: DelegateToSubagent,
    tools: list[Any],
    run_inner_side_effect: Any,
) -> dict[str, Any]:

    reg = ToolRegistry(services={})
    for t in tools:
        reg.register(t)
    reg.register(SpecializedWorkflowFinished())
    reg.register(writer_gateway)

    ctx = MagicMock(spec=ToolContext)
    ctx.ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.services = {"tools": reg}
    ctx.stop_checker = lambda: False

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.doc.specialized_base.format_shapes_canvas_context", return_value=""),
        patch("plugin.doc.specialized_base.run_inner_tool_agent", side_effect=run_inner_side_effect),
    ):
        return writer_gateway.execute(ctx, domain="shapes", task="Draw a box")


def test_delegate_shapes_reports_created_counts(
    writer_gateway: DelegateToSubagent,
) -> None:
    def _run_inner(_ctx, smol_tools, **_kw):
        by_name = {t.name: t for t in smol_tools}
        by_name["shape_upsert"].forward()
        by_name["workflow_finished"].forward(answer="Placed Box")
        return {"status": "ok", "finished": True, "answer": "Placed Box"}

    result = _run_shapes_delegation(writer_gateway, [_fake_upsert_tool()], _run_inner)
    assert result["status"] == "ok"
    assert result["shapes_created"] == 1
    assert result["connectors_created"] == 0
    assert result["created_names"] == ["Box"]
    assert result["pages"] == [0]
    assert "note" not in result


def test_delegate_shapes_user_stop_keeps_counts(
    writer_gateway: DelegateToSubagent,
) -> None:
    from plugin.writer.specialized_base import ToolWriterShapeBase

    class _WarningUpsert(ToolWriterShapeBase):
        name = "shape_upsert"
        description = "Fake upsert."
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kw):
            return {
                "status": "ok",
                "action": "create",
                "name": "Box",
                "page": 0,
                "index": 0,
                "warning": "Font fell back",
            }

    def _run_inner(_ctx, smol_tools, **_kw):
        by_name = {t.name: t for t in smol_tools}
        by_name["shape_upsert"].forward()
        return {"status": "error", "code": "USER_STOPPED", "message": "Stopped by user."}

    result = _run_shapes_delegation(writer_gateway, [_WarningUpsert()], _run_inner)
    assert result["status"] == "error"
    assert result["code"] == "USER_STOPPED"
    assert result["shapes_created"] == 1
    assert result["edits"] == {"shape_upsert": 1}
    assert result["warnings"] == ["Font fell back"]
    assert "note" not in result


def test_delegate_shapes_finish_only_reports_zero_counts(
    writer_gateway: DelegateToSubagent,
) -> None:
    from plugin.doc.specialized_catalog import NO_EDIT_TOOL_NOTE

    def _run_inner(_ctx, smol_tools, **_kw):
        by_name = {t.name: t for t in smol_tools}
        by_name["workflow_finished"].forward(answer="Done")
        return {"status": "ok", "finished": True, "answer": "Done"}

    result = _run_shapes_delegation(writer_gateway, [_fake_upsert_tool()], _run_inner)
    assert result["status"] == "ok"
    assert result["shapes_created"] == 0
    assert result["connectors_created"] == 0
    assert result["shapes_changed"] == 0
    assert result["shapes_deleted"] == 0
    assert result["note"] == NO_EDIT_TOOL_NOTE


def test_delegate_shapes_unrecovered_error_keeps_counts(
    writer_gateway: DelegateToSubagent,
) -> None:
    from plugin.writer.specialized_base import ToolWriterShapeBase

    class _FakeConnect(ToolWriterShapeBase):
        name = "shape_connect"
        description = "Fake connect."
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kw):
            return {"status": "error", "message": "Target shape not found"}

    def _run_inner(_ctx, smol_tools, **_kw):
        by_name = {t.name: t for t in smol_tools}
        by_name["shape_upsert"].forward()
        by_name["shape_connect"].forward()
        by_name["workflow_finished"].forward(answer="Partially done")
        return {"status": "ok", "finished": True, "answer": "Partially done"}

    result = _run_shapes_delegation(writer_gateway, [_fake_upsert_tool(), _FakeConnect()], _run_inner)
    assert result["status"] == "error"
    assert result["code"] == "SPECIALIZED_TOOL_ERROR"
    assert result["shapes_created"] == 1
    assert result["edits"] == {"shape_upsert": 1}
    assert result["tool_errors"] == [{"tool": "shape_connect", "message": "Target shape not found"}]


def test_calc_gateway_enum_keeps_forms_on_spreadsheet() -> None:
    # Before this fix the base declared TextDocument only, so Calc documents lost forms.
    import plugin.writer.specialized.forms  # noqa: F401
    from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE

    assert "forms" in DelegateToSubagent().domains_for_services(frozenset({CALC_DOCUMENT_SERVICE}))


def test_draw_gateway_impress_only_domain_on_drawing_returns_unsupported_document() -> None:
    from plugin.draw.transitions import GetSlideLayout, SetSlideLayout
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE

    gw = DelegateToSubagent()
    reg = ToolRegistry(services={})
    reg.register(gw)
    reg.register(SetSlideLayout())
    reg.register(GetSlideLayout())
    reg.register(SpecializedWorkflowFinished())

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == DRAW_DOCUMENT_SERVICE

    ctx = MagicMock(spec=ToolContext)
    ctx.doc = doc
    ctx.doc_type = "draw"
    ctx.uno_services_supported = frozenset({DRAW_DOCUMENT_SERVICE})
    ctx.services = {"tools": reg}
    ctx.status_callback = None

    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
        ctx.caller = "chat"
        out = gw.execute(ctx, domain="slide_layouts", task="Set layout")
        assert out["status"] == "error"
        assert out["code"] == "UNSUPPORTED_DOCUMENT"
        assert "slide_layouts" not in out["details"]["available"]
        assert "shapes" in out["details"]["available"]
        assert "web_research" in out["details"]["available"]

        ctx.caller = "mcp"
        out_mcp = gw.execute(ctx, domain="slide_layouts", task="Set layout")
        assert out_mcp["status"] == "error"
        assert out_mcp["code"] == "UNSUPPORTED_DOCUMENT"
        assert "web_research" not in out_mcp["details"]["available"]
        assert "shapes" in out_mcp["details"]["available"]

        ctx.uno_services_supported = frozenset()
        out_unknown = gw.execute(ctx, domain="slide_layouts", task="Set layout")
        assert out_unknown["status"] == "error"
        assert "No specialized tools found" in out_unknown["message"]


def test_delegate_mcp_returns_listing_errors() -> None:
    from plugin.mcp_client.client import McpClientError

    gw = DelegateToSubagent()
    ctx = MagicMock(spec=ToolContext)
    ctx.status_callback = None

    with (
        patch("plugin.mcp_client.client.mcp_domain_tools", side_effect=McpClientError("No external MCP server is set up", code="MCP_CLIENT_NOT_CONFIGURED")),
        patch("plugin.doc.specialized_base.run_inner_tool_agent") as mock_agent,
    ):
        out = gw.execute(ctx, domain="mcp", task="List files")

    assert out["status"] == "error"
    assert out["code"] == "MCP_CLIENT_NOT_CONFIGURED"
    mock_agent.assert_not_called()


def test_mcp_server_schema_hides_chat_only_domain() -> None:
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL
    from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE
    from plugin.writeragent_hooks import register_writeragent_prompt_hooks, register_writeragent_tool_filters

    register_writeragent_prompt_hooks()
    services = MagicMock()
    services.document.get_active_document.return_value = None
    registry = ToolRegistry(services)
    registry.register(DelegateToSubagent())
    register_writeragent_tool_filters(registry)

    with patch("plugin.mcp_client.client.configured_servers", return_value=[{"name": "claw", "url": "http://localhost"}]):
        for kwargs in (
            {"doc_type": None, "filter_doc_type": False},
            {"doc_type": "writer"},
            {"doc_type": "calc", "uno_services_supported": frozenset({CALC_DOCUMENT_SERVICE})},
            {"doc_type": "draw", "uno_services_supported": frozenset({DRAW_DOCUMENT_SERVICE})},
        ):
            schemas = registry.get_schemas("mcp", **kwargs)
            delegate = next(s for s in schemas if s["name"] == DELEGATE_SUBAGENT_TOOL)
            domain_prop = delegate["inputSchema"]["properties"]["domain"]
            assert "mcp" not in domain_prop["enum"]
            assert "web_research" not in domain_prop["enum"]
            assert "mcp" not in domain_prop["description"]
            assert "mcp" not in delegate["description"]
            if kwargs.get("doc_type") is None:
                assert "sheets" in domain_prop["enum"]
                assert "slide_layouts" in domain_prop["enum"]

        chat_schemas = registry.get_schemas("openai", doc_type="writer", ctx=object())
        chat_delegate = next(s for s in chat_schemas if s["function"]["name"] == DELEGATE_SUBAGENT_TOOL)
        assert "mcp" in chat_delegate["function"]["parameters"]["properties"]["domain"]["enum"]
