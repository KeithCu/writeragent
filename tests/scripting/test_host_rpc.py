# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for venv → LibreOffice tool RPC (host side)."""

from __future__ import annotations

import io
import os
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.ipc import read_pickle_frame
from plugin.scripting.host_rpc import (
    TOOL_RPC_DISABLED,
    execute_tool,
    handle_tool_call_frame,
    resolve_allowed_tools,
)


def test_resolve_allowed_tools_unrestricted():
    assert resolve_allowed_tools(None) is None


def test_resolve_allowed_tools_disabled():
    assert resolve_allowed_tools(TOOL_RPC_DISABLED) == frozenset()
    assert resolve_allowed_tools("") == frozenset()


def test_resolve_allowed_tools_librepy_domain_stays_unrestricted():
    """No writeragent_api: a domain string must not disable every tool RPC."""
    with patch("plugin.scripting.host_tool_call.writeragent_api_module", return_value=None):
        assert resolve_allowed_tools("writer") is None
        assert resolve_allowed_tools("shapes, footnotes, core") is None
    # The proxy is present: an unknown name is still a real allowlist.
    unknown = resolve_allowed_tools("not-a-domain")
    assert unknown is not None
    assert "document_list_open" in unknown


def test_resolve_allowed_tools_writer_domain_includes_apply():
    allowed = resolve_allowed_tools("writer")
    assert allowed is not None
    assert "apply_content" in allowed
    assert "document_list_open" in allowed
    assert "write_range" not in allowed


def test_resolve_allowed_tools_plural_domain_name():
    # Chat specialized_domain is "footnotes"; generated DOMAIN_TOOLS key is "footnotes".
    allowed = resolve_allowed_tools("footnotes")
    assert allowed is not None
    assert "footnote_insert" in allowed
    assert "document_list_open" in allowed


def test_format_script_api_catalog_embeds_full_proxy_docstrings():
    """Inner catalog is the generated Args text, not a one-line summary."""
    import inspect

    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import (
        _proxy_methods_by_tool,
        format_script_api_catalog,
        inner_script_tool_domain,
    )
    from plugin.scripting.writeragent_api import DOMAIN_TOOLS

    catalog = format_script_api_catalog(["shapes"])
    assert "wa.document.list_open()" in catalog
    assert "wa.shape.upsert(" in catalog
    assert "wa.footnote." not in catalog

    methods = _proxy_methods_by_tool(api)
    for tool_name in (*DOMAIN_TOOLS["core"], *DOMAIN_TOOLS["shapes"]):
        _ns, method = methods[tool_name]
        doc = inspect.cleandoc(method.__doc__ or "")
        assert doc
        assert doc in catalog

    both = format_script_api_catalog(["footnotes", "shapes"])
    assert both.count("core:\n") == 1
    assert both.count("shapes:\n") == 1
    assert both.count("footnotes:\n") == 1
    assert inspect.cleandoc(api.footnote.insert.__doc__ or "") in both
    assert inspect.cleandoc(api.shape.upsert.__doc__ or "") in both
    assert inner_script_tool_domain(["shapes", "footnotes"]) == "shapes,footnotes,core"


def test_format_script_api_catalog_empty_without_proxy():
    """LibrePy omits writeragent_api; the inner prompt then has no catalog."""
    from plugin.scripting.host_rpc import (
        _format_script_api_catalog_cached,
        format_script_api_catalog,
        format_script_api_help,
    )

    _format_script_api_catalog_cached.cache_clear()
    with patch("plugin.scripting.host_tool_call.writeragent_api_module", return_value=None):
        assert format_script_api_catalog(["shapes_empty_1"]) == ""
        assert format_script_api_help() == "writeragent API proxies are not available in this build."


def test_inner_script_allowlist_unions_core_without_widening_other_scopes():
    """Inner DTD scripts may call core. Bare domains, None, and =PY() stay put."""
    from plugin.scripting.host_rpc import inner_script_tool_domain
    from plugin.scripting.writeragent_api import DOMAIN_TOOLS

    allowed = resolve_allowed_tools(inner_script_tool_domain(["shapes"]))
    assert allowed is not None
    assert set(DOMAIN_TOOLS["core"]) <= allowed
    assert "shape_upsert" in allowed
    assert "footnote_insert" not in allowed
    assert "python_run_script" not in allowed

    # A domain string that is not the inner path does not pick up core.
    writer = resolve_allowed_tools("writer")
    assert writer is not None
    assert "apply_content" in writer
    assert "document_undo" not in writer
    assert "web_research" not in writer
    assert "document_list_open" in writer

    assert resolve_allowed_tools(None) is None
    assert resolve_allowed_tools("") == frozenset()
    assert resolve_allowed_tools("python") is not None
    assert "math_run_symbolic" in resolve_allowed_tools("python")
    assert "python_run_script" not in resolve_allowed_tools("python")


def test_resolve_allowed_tools_shapes_and_multi_domain_union():
    """Inner python_delegate_domains passes specialized names, including a comma-separated union."""
    shapes = resolve_allowed_tools("shapes")
    assert shapes is not None
    assert "shape_upsert" in shapes
    assert "shape_upsert_many" in shapes
    assert "shape_get_summary" in shapes
    assert "footnote_insert" not in shapes
    assert "document_list_open" in shapes

    union = resolve_allowed_tools("shapes, footnotes")
    assert union is not None
    assert "shape_upsert" in union
    assert "shape_upsert_many" in union
    assert "footnote_insert" in union
    assert "sort_range" not in union
    assert "document_list_open" in union
    assert union == shapes | resolve_allowed_tools("footnotes")


@pytest.mark.parametrize("tool_name", ["python_run_script"])
def test_execute_tool_blocks_tools_listed_in_blocked_from_venv(tool_name):
    with pytest.raises(RuntimeError, match="cannot run from a venv script"):
        execute_tool(tool_name, {"code": "result = 1"})


def test_execute_tool_disabled_during_py_recalc():
    with pytest.raises(RuntimeError, match=r"=PY\(\)"):
        execute_tool("apply_content", {"content": ["x"]}, allowed_tools=frozenset())


def test_execute_tool_named_scripts_blocked_during_py_recalc():
    """=PY() empty allowlist must not list or read stored script source."""
    for tool_name in ("get_named_python_script", "list_named_python_scripts"):
        with pytest.raises(RuntimeError, match=r"=PY\(\)"):
            execute_tool(tool_name, {"name": "Helpers"}, allowed_tools=frozenset())


def test_execute_tool_rejects_out_of_domain():
    with pytest.raises(RuntimeError, match="not available"):
        execute_tool("write_range", {}, allowed_tools=frozenset({"apply_content"}))


def test_handle_tool_call_frame_writes_ok_response():
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"status": "ok"}) as mock_tool:
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "abc", "tool": "apply_content", "args": {"content": ["<p>Hi</p>"], "target": "end"}},
            stdin_write=written.append,
        )
    assert handled is True
    mock_tool.assert_called_once()
    assert mock_tool.call_args[0][0] == "apply_content"
    assert mock_tool.call_args[0][1]["target"] == "end"
    assert len(written) == 1
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "ok"
    assert resp["id"] == "abc"
    assert resp["result"] == {"status": "ok"}


def test_execute_tool_prefers_script_session_document():
    from plugin.framework.doc_type import DocumentType

    focused = MagicMock()
    bound = MagicMock()
    registry = MagicMock()
    registry.services = {}
    registry.execute.return_value = {"status": "ok"}
    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=MagicMock()),
        patch("plugin.scripting.host_rpc.get_active_document", return_value=focused) as mock_active,
        patch("plugin.scripting.session_manager.document_for_script_session", return_value=bound) as mock_session,
        patch("plugin.app.get_tools", return_value=registry),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.DRAW),
    ):
        execute_tool(
            "export_presentation_project",
            {"project_path": "/p"},
            script_session_id="ppt_master:file:///deck-b.odp",
        )
    mock_session.assert_called_once()
    assert mock_session.call_args.args[1] == "ppt_master:file:///deck-b.odp"
    mock_active.assert_not_called()
    assert registry.execute.call_args.args[1].doc is bound


def test_execute_tool_uses_pinned_document_not_front_window():
    from plugin.framework.doc_type import DocumentType
    from plugin.scripting.session_manager import pin_script_document, release_script_document

    focused = MagicMock()
    bound = MagicMock()
    registry = MagicMock()
    registry.services = {}
    registry.execute.return_value = {"status": "ok"}
    token = pin_script_document(bound)
    try:
        with (
            patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
            patch("plugin.scripting.host_rpc.get_ctx", return_value=MagicMock()),
            patch("plugin.scripting.host_rpc.get_active_document", return_value=focused) as mock_active,
            patch("plugin.scripting.session_manager.get_desktop") as mock_desktop,
            patch("plugin.app.get_tools", return_value=registry),
            patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.DRAW),
        ):
            execute_tool("shape_upsert", {"action": "create"}, script_session_id=token)
        mock_desktop.assert_not_called()
        mock_active.assert_not_called()
        assert registry.execute.call_args.args[1].doc is bound
    finally:
        release_script_document(token)


def test_handle_tool_call_frame_refuses_when_stopped():
    from plugin.framework.send_cancellation import SendCancellation

    scope = SendCancellation()
    scope.cancel()
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool") as mock_tool:
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "stop1", "tool": "export_presentation_project", "args": {}},
            stdin_write=written.append,
            cancel=scope,
        )
    assert handled is True
    mock_tool.assert_not_called()
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["code"] == "USER_STOPPED"
    assert resp["id"] == "stop1"


def test_handle_tool_call_frame_broken_pipe_does_not_abort_stop_or_reply():
    """A dead worker pipe must not escape the USER_STOPPED or result write."""
    from plugin.framework.send_cancellation import SendCancellation

    scope = SendCancellation()
    scope.cancel()

    def _broken(_blob: bytes) -> None:
        raise BrokenPipeError("stdin closed")

    with patch("plugin.scripting.host_rpc.execute_tool") as mock_tool:
        stopped = handle_tool_call_frame(
            {"type": "tool_call", "id": "stop1", "tool": "export_presentation_project", "args": {}},
            stdin_write=_broken,
            cancel=scope,
        )
    assert stopped is True
    mock_tool.assert_not_called()

    def _oserror(_blob: bytes) -> None:
        raise OSError("stdin closed")

    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"status": "ok"}):
        ok = handle_tool_call_frame(
            {"type": "tool_call", "id": "ok1", "tool": "apply_content", "args": {}},
            stdin_write=_oserror,
        )
    assert ok is True
    with patch("plugin.scripting.host_rpc.execute_tool", side_effect=RuntimeError("boom")):
        failed = handle_tool_call_frame(
            {"type": "tool_call", "id": "e1", "tool": "apply_content", "args": {}},
            stdin_write=_oserror,
        )
    assert failed is True

    def _valueerror(_blob: bytes) -> None:
        raise ValueError("I/O operation on closed file")

    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"status": "ok"}):
        ve_ok = handle_tool_call_frame(
            {"type": "tool_call", "id": "ok2", "tool": "apply_content", "args": {}},
            stdin_write=_valueerror,
        )
    assert ve_ok is True


def test_handle_tool_call_frame_writes_error_response():
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", side_effect=RuntimeError("boom")):
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "e1", "tool": "apply_content", "args": {}},
            stdin_write=written.append,
        )
    assert handled is True
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["id"] == "e1"
    assert "boom" in resp["message"]
    assert "code" not in resp


def test_handle_tool_call_frame_uno_message_skips_str():
    import plugin.framework.logging  # noqa: F401  # ensures the log-record factory is installed

    calls: list[str] = []

    class HostileUno(Exception):
        __pyunostruct__ = "com.sun.star.uno.RuntimeException"
        Message = "boom"

        def __str__(self) -> str:
            calls.append("str")
            raise AssertionError("str() called on hostile UNO exception")

        def __repr__(self) -> str:
            calls.append("repr")
            raise AssertionError("repr() called on hostile UNO exception")

    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", side_effect=HostileUno()):
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "e_uno", "tool": "apply_content", "args": {}},
            stdin_write=written.append,
        )
    assert handled is True
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["id"] == "e_uno"
    assert resp["message"] == "boom"
    assert "code" not in resp
    assert calls == []

    class HostileUnoEmptyMessage(Exception):
        __pyunostruct__ = "com.sun.star.uno.RuntimeException"
        Message = ""

        def __str__(self) -> str:
            calls.append("str")
            raise AssertionError("str() called on hostile UNO exception with empty message")

        def __repr__(self) -> str:
            calls.append("repr")
            raise AssertionError("repr() called on hostile UNO exception with empty message")

    written_empty: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", side_effect=HostileUnoEmptyMessage()):
        handled_empty = handle_tool_call_frame(
            {"type": "tool_call", "id": "e_uno_empty", "tool": "apply_content", "args": {}},
            stdin_write=written_empty.append,
        )
    assert handled_empty is True
    resp_empty = read_pickle_frame(io.BytesIO(written_empty[0]), require_dict=True)
    assert resp_empty is not None
    assert resp_empty["status"] == "error"
    assert resp_empty["id"] == "e_uno_empty"
    assert resp_empty["message"] == "HostileUnoEmptyMessage"
    assert "code" not in resp_empty
    assert calls == []


def test_handle_tool_call_frame_blank_message_uses_type_name():
    written_blank: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", side_effect=RuntimeError("")):
        handled_blank = handle_tool_call_frame(
            {"type": "tool_call", "id": "e_blank", "tool": "apply_content", "args": {}},
            stdin_write=written_blank.append,
        )
    assert handled_blank is True
    resp_blank = read_pickle_frame(io.BytesIO(written_blank[0]), require_dict=True)
    assert resp_blank is not None
    assert resp_blank["status"] == "error"
    assert resp_blank["id"] == "e_blank"
    assert resp_blank["message"] == "RuntimeError"
    assert "code" not in resp_blank


def test_handle_tool_call_frame_includes_error_code():
    from plugin.framework.errors import ToolExecutionError

    written: list[bytes] = []
    with patch(
        "plugin.scripting.host_rpc.execute_tool",
        side_effect=ToolExecutionError("cancelled by user", code="USER_STOPPED"),
    ):
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "e2", "tool": "apply_content", "args": {}},
            stdin_write=written.append,
        )
    assert handled is True
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["id"] == "e2"
    assert resp["code"] == "USER_STOPPED"
    assert "cancelled by user" in resp["message"]



def test_handle_non_tool_call_returns_false():
    assert handle_tool_call_frame({"status": "ok", "result": 1}, stdin_write=MagicMock()) is False
    assert handle_tool_call_frame({"type": "worker_event"}, stdin_write=MagicMock()) is False


def test_handle_tool_call_frame_rejects_non_dict_args():
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool") as mock_tool:
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "e1", "tool": "apply_content", "args": ["not", "a", "dict"]},
            stdin_write=written.append,
        )
    assert handled is True
    mock_tool.assert_not_called()
    assert len(written) == 1
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["id"] == "e1"
    assert "args must be a dictionary" in resp["message"]


def test_handle_tool_call_frame_unpicklable_result():
    written: list[bytes] = []

    def unpicklable():
        return lambda x: x

    with patch("plugin.scripting.host_rpc.execute_tool", return_value=unpicklable()):
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "u1", "tool": "apply_content", "args": {}},
            stdin_write=written.append,
        )
    assert handled is True
    assert len(written) == 1
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["id"] == "u1"
    assert "Result not serializable" in resp["message"]


def test_rpc_call_drops_none_kwargs():
    import plugin.scripting.writeragent_api as api

    with patch.dict(os.environ, {"WRITERAGENT_IS_WORKER": "1", "WRITERAGENT_COMPUTE_WORKER": "0"}), patch(
        "plugin.framework.ipc.exchange_tool_call", return_value={}
    ) as mock_exchange:
        api.call_host_tool("apply_content", content=["<p>Hi</p>"], target="end", dry_run=None, regex=None)
    mock_exchange.assert_called_once_with(
        "apply_content",
        {"content": ["<p>Hi</p>"], "target": "end"},
    )


def test_run_code_in_user_venv_forwards_python_tool_domain():
    from plugin.scripting.venv_worker import run_code_in_user_venv

    with patch("plugin.scripting.venv_worker.get_worker_manager") as mock_mgr, patch(
        "plugin.scripting.venv_worker.get_config", return_value=""
    ):
        manager = MagicMock()
        mock_mgr.return_value = (manager, None)
        manager.execute.return_value = {"status": "ok", "result": 1}
        run_code_in_user_venv("result = 1", python_tool_domain="writer")
        req = manager.execute.call_args.args[0]
        assert req.python_tool_domain == "writer"


def test_resolve_allowed_tools_indexes_and_exempt_domains():
    allowed_indexes = resolve_allowed_tools("indexes")
    assert allowed_indexes is not None
    assert "index_create" in allowed_indexes
    assert "document_list_open" in allowed_indexes

    allowed_images = resolve_allowed_tools("images")
    assert allowed_images is not None
    assert "image_insert" in allowed_images


def test_handle_tool_call_frame_invalid_tool_name_type():
    written: list[bytes] = []
    handled = handle_tool_call_frame(
        {"type": "tool_call", "id": "1", "tool": None},
        stdin_write=written.append,
    )

    assert handled is True
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert "Invalid tool_call: None" in resp["message"]

def test_proxy_methods_by_tool_uses_tool_methods():
    from plugin.scripting.host_rpc import _proxy_methods_by_tool
    import plugin.scripting.writeragent_api as api

    methods = _proxy_methods_by_tool(api)
    assert "shape_upsert" in methods
    assert methods["shape_upsert"] == ("shape", api.shape.upsert)
    assert "document_list_open" in methods
    assert methods["document_list_open"] == ("document", api.document.list_open)


def test_writeragent_api_in_process_rpc_call_preserves_error_code():
    import plugin.scripting.writeragent_api as api

    # 1. execute_tool raises exception with code attribute (e.g. USER_STOPPED)
    class StoppedError(Exception):
        code = "USER_STOPPED"

    with (
        patch.dict(os.environ, {"WRITERAGENT_IS_WORKER": "0", "WRITERAGENT_COMPUTE_WORKER": "0"}),
    ):
        from plugin.scripting.host_tool_call import set_process_role

        set_process_role(None)
        with patch(
            "plugin.scripting.host_rpc.execute_tool",
            side_effect=StoppedError("operation stopped"),
        ):
            with pytest.raises(RuntimeError, match="operation stopped") as exc_info:
                api.call_host_tool("test_tool")
            assert getattr(exc_info.value, "code", None) == "USER_STOPPED"

        class CustomError(Exception):
            code = "PERMISSION_DENIED"

        with patch("plugin.scripting.host_rpc.execute_tool", side_effect=CustomError("denied")):
            with pytest.raises(RuntimeError, match="denied") as exc_info:
                api.call_host_tool("test_tool")
            assert getattr(exc_info.value, "code", None) == "PERMISSION_DENIED"


def test_execute_tool_copies_stop_onto_tool_context():
    from plugin.framework.doc_type import DocumentType
    from plugin.framework.send_cancellation import SendCancellation

    focused = MagicMock()
    bound = MagicMock()
    registry = MagicMock()
    registry.services = {}
    tool = MagicMock()
    tool.is_async.return_value = True
    registry.get.return_value = tool
    registry.execute.return_value = {"status": "ok"}

    scope = SendCancellation()
    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=MagicMock()),
        patch("plugin.scripting.host_rpc.get_active_document", return_value=focused),
        patch("plugin.scripting.session_manager.document_for_script_session", return_value=bound),
        patch("plugin.app.get_tools", return_value=registry),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.DRAW),
    ):
        execute_tool(
            "export_presentation_project",
            {"project_path": "/p"},
            send_cancellation=scope,
        )
    tctx = registry.execute.call_args.args[1]
    assert tctx.send_cancellation is scope
    assert tctx.doc_type == "draw"
    assert tctx.services is registry.services


def test_execute_tool_populates_live_uno_services_for_draw_doc():
    from plugin.draw.headers_footers import GetHeadersFooters
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, DocumentType
    from plugin.framework.tool import tool_supports_document

    class FakeDrawDoc:
        def supportsService(self, name):
            return name == DRAW_DOCUMENT_SERVICE

    registry = MagicMock()
    registry.services = {}
    tool = MagicMock()
    tool.is_async.return_value = False
    registry.get.return_value = tool
    registry.execute.return_value = {"status": "ok"}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=MagicMock()),
        patch("plugin.scripting.session_manager.document_for_script_session", return_value=FakeDrawDoc()),
        patch("plugin.app.get_tools", return_value=registry),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.DRAW),
    ):
        execute_tool("slide_get_header_footer", {"page": 0, "is_master_page": True})

    tctx = registry.execute.call_args.args[1]
    assert tctx.uno_services_supported == frozenset({DRAW_DOCUMENT_SERVICE})
    assert tool_supports_document(GetHeadersFooters, doc_type=tctx.doc_type, uno_services_supported=tctx.uno_services_supported) is False


def test_execute_tool_unknown_document_type_is_empty_string():
    from plugin.framework.doc_type import DocumentType

    bound = MagicMock()
    registry = MagicMock()
    registry.services = {}
    registry.execute.return_value = {"status": "ok"}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn: fn()),
        patch("plugin.scripting.host_rpc.get_ctx", return_value=MagicMock()),
        patch("plugin.scripting.session_manager.document_for_script_session", return_value=bound),
        patch("plugin.app.get_tools", return_value=registry),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.UNKNOWN),
    ):
        execute_tool("shape_upsert", {"action": "create"})
    tctx = registry.execute.call_args.args[1]
    assert tctx.doc_type == ""


def test_handle_tool_call_frame_forwards_cancel_to_execute_tool():
    from plugin.framework.send_cancellation import SendCancellation

    scope = SendCancellation()
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"status": "ok"}) as mock_tool:
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "fwd1", "tool": "apply_content", "args": {}},
            stdin_write=written.append,
            cancel=scope,
        )
    assert handled is True
    assert mock_tool.call_args.kwargs["send_cancellation"] is scope


def test_handle_tool_call_frame_oversized_result_is_error_frame(monkeypatch):
    from plugin.framework.ipc import IpcPayloadSizeError, pack_pickle_frame as real_pack

    first = True

    def mock_pack(payload, **kwargs):
        nonlocal first
        if first:
            first = False
            raise IpcPayloadSizeError("Pickle frame exceeds maximum payload size: 99")
        return real_pack(payload, **kwargs)

    monkeypatch.setattr("plugin.scripting.host_rpc.pack_pickle_frame", mock_pack)
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"blob": "x"}):
        handled = handle_tool_call_frame(
            {"type": "tool_call", "id": "over1", "tool": "apply_content", "args": {}},
            stdin_write=written.append,
        )
    assert handled is True
    assert len(written) == 1
    resp = read_pickle_frame(io.BytesIO(written[0]), require_dict=True)
    assert resp is not None
    assert resp["status"] == "error"
    assert resp["id"] == "over1"
    assert "99" in resp["message"]


def test_handle_tool_call_frame_second_pack_failure_propagates(monkeypatch):
    from plugin.framework.ipc import IpcPayloadSizeError

    def mock_pack(payload, **kwargs):
        raise IpcPayloadSizeError("Pickle frame exceeds maximum payload size: 99")

    monkeypatch.setattr("plugin.scripting.host_rpc.pack_pickle_frame", mock_pack)
    written: list[bytes] = []
    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"blob": "x"}):
        with pytest.raises(IpcPayloadSizeError):
            handle_tool_call_frame(
                {"type": "tool_call", "id": "over2", "tool": "apply_content", "args": {}},
                stdin_write=written.append,
            )


def test_handle_tool_call_frame_write_timeout_propagates():
    def _timeout_write(_blob: bytes) -> None:
        raise RuntimeError("host RPC response timed out")

    with patch("plugin.scripting.host_rpc.execute_tool", return_value={"status": "ok"}):
        with pytest.raises(RuntimeError, match="timed out"):
            handle_tool_call_frame(
                {"type": "tool_call", "id": "to1", "tool": "apply_content", "args": {}},
                stdin_write=_timeout_write,
            )


def test_every_domain_tool_resolves_to_a_proxy_method():
    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import _proxy_methods_by_tool

    methods = _proxy_methods_by_tool(api)
    assert methods["style_import"] == ("style", api.style.import_)
    assert methods["sql_query_folder"] == ("sql", api.sql.query_folder)
    missing_or_not_callable = [
        tool_name
        for tool_names in api.DOMAIN_TOOLS.values()
        for tool_name in tool_names
        if tool_name not in methods or not callable(methods[tool_name][1])
    ]
    assert missing_or_not_callable == []
    assert api.TOOL_METHODS["style_import"] == ("style", "import_")
    assert api.TOOL_METHODS["sql_query_folder"] == ("sql", "query_folder")


def test_format_script_api_catalog_prints_identifier_safe_calls():
    import inspect
    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import (
        _format_script_api_catalog_cached,
        format_script_api_catalog,
    )

    _format_script_api_catalog_cached.cache_clear()
    catalog = format_script_api_catalog(["styles", "python/sql"])
    assert "python/sql:\n" in catalog
    assert "styles:\n" in catalog
    assert "wa.style.import_(" in catalog
    assert "wa.sql.query_folder(" in catalog
    assert inspect.cleandoc(api.style.import_.__doc__ or "") in catalog
    assert inspect.cleandoc(api.sql.query_folder.__doc__ or "") in catalog
    assert "wa.python/sql." not in catalog


def test_wa_help_known_name_matches_prompt_catalog():
    """wa.help('shape.upsert') returns the exact signature/docstring text from the prompt catalog."""
    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import (
        _format_script_api_catalog_cached,
        format_script_api_catalog,
    )

    _format_script_api_catalog_cached.cache_clear()
    catalog = format_script_api_catalog(["shapes"])
    assert "wa.help(" in catalog

    help_text = api.help("shape.upsert")
    assert help_text.startswith("wa.shape.upsert(")
    assert help_text in catalog
    assert api.help("wa.shape.upsert") == help_text


def test_wa_help_no_arg_lists_namespaces_and_methods():
    from plugin.scripting.host_rpc import format_script_api_help
    import plugin.scripting.writeragent_api as api

    listing = api.help()
    assert listing == format_script_api_help()
    assert "shape:" in listing
    assert "upsert" in listing
    assert "document:" in listing
    assert "list_open" in listing
    assert "python_run_script" not in listing


def test_wa_help_unknown_name_lists_close_matches():
    import plugin.scripting.writeragent_api as api

    typo = api.help("shape.upser")
    assert "shape.upsert" in typo

    far = api.help("qqqqq")
    assert far
    assert "shape.upsert" not in far


def test_wa_help_via_worker_ipc_frame():
    """wa.help() goes through the same Pickle5 tool_call host RPC path as other proxy calls."""
    from plugin.scripting.host_rpc import format_script_api_help

    written = io.BytesIO()
    keep_going = handle_tool_call_frame(
        {"type": "tool_call", "id": "h1", "tool": "writeragent_help", "args": {"name": "shape.upsert"}},
        stdin_write=written.write,
    )
    assert keep_going is True
    written.seek(0)
    reply = read_pickle_frame(written)
    assert reply["status"] == "ok"
    assert reply["id"] == "h1"
    assert reply["result"] == format_script_api_help("shape.upsert")


def test_wa_help_refused_during_py_recalc():
    with pytest.raises(RuntimeError, match="=PY\\(\\) recalculation"):
        execute_tool("writeragent_help", {}, allowed_tools=frozenset())


def test_section_and_structural_proxies_and_allowlists(monkeypatch):
    import plugin.scripting.writeragent_api as api

    assert "section_list" in api.DOMAIN_TOOLS["sections"]
    assert "section_get_info" in api.DOMAIN_TOOLS["sections"]
    assert "section_read" in api.DOMAIN_TOOLS["sections"]
    assert api.TOOL_METHODS["section_list"] == ("section", "__iter__")
    assert api.TOOL_METHODS["section_get_info"] == ("section", "__getitem__")
    assert api.TOOL_METHODS["section_read"] == ("section", "read")

    sections_allowed = resolve_allowed_tools("sections")
    assert sections_allowed is not None
    assert {"section_list", "section_get_info", "section_read", "section_create"} <= sections_allowed

    structural_allowed = resolve_allowed_tools("structural")
    assert structural_allowed is not None
    assert "section_list" in structural_allowed
    assert "section_get_info" in structural_allowed

    calls: list[tuple[str, dict[str, object]]] = []

    def _fake_call(tool: str, **kwargs: object):
        calls.append((tool, kwargs))
        if tool == "section_list":
            return {"status": "ok", "sections": [{"name": "Intro"}], "count": 1}
        if tool == "section_get_info":
            return {"status": "ok", "name": "Intro", "column_count": 2}
        return {"status": "ok"}

    monkeypatch.setattr(api, "call_host_tool", _fake_call)

    assert [s.name for s in api.section] == ["Intro"]
    assert api.section["Intro"].column_count == 2
    api.section.read("Intro")

    assert calls == [
        ("section_list", {}),
        ("section_get_info", {"name": "Intro"}),
        ("section_read", {"name": "Intro"}),
    ]


def test_ranges_allowlist_spans_two_namespaces():
    from plugin.scripting.host_rpc import _format_script_api_catalog_cached, format_script_api_catalog

    allowed = resolve_allowed_tools("ranges")
    assert allowed is not None
    assert {"sort_range", "named_range_add"} <= allowed

    _format_script_api_catalog_cached.cache_clear()
    catalog = format_script_api_catalog(["ranges"])
    assert "wa.calc.sort_range(" in catalog
    assert "wa.named_range.add(" in catalog


def test_wa_help_accepts_tool_name():
    import plugin.scripting.writeragent_api as api

    by_tool = api.help("read_range")
    by_ns = api.help("calc.read_range")
    assert by_tool.startswith("wa.calc.read_range(")
    assert by_tool == by_ns


def test_no_namespace_shadows_alias_import():
    import plugin.scripting.writeragent_api as api
    from tests.harness.strip_bundle import is_release_build

    assert "vision" not in api.__all__
    if not is_release_build():
        from scripts.generate_tool_proxies import alias_import_names

        namespaces = {ns for ns, _method in api.TOOL_METHODS.values()}
        assert not (namespaces & alias_import_names())


def test_catalog_and_help_show_collection_forms():
    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import _format_script_api_catalog_cached, format_script_api_catalog

    _format_script_api_catalog_cached.cache_clear()
    catalog = format_script_api_catalog(["sheets"])
    assert "for item in wa.sheet" in catalog
    assert "wa.sheet[sheet]" in catalog
    assert "wa.sheet.delete(" in catalog
    assert "wa.sheet.rename(" in catalog
    assert "wa.sheet.list(" not in catalog

    assert api.help("sheet.delete").startswith("wa.sheet.delete(")
    assert api.help("bookmark_delete").startswith("del wa.bookmark[name]")
    assert api.help("bookmark_get").startswith("wa.bookmark[name]")
    full_help = api.help()
    assert "wa.bookmark[name] (bookmark_get)" in full_help
    assert "__getitem__" not in full_help


def test_format_script_api_catalog_app_domains_use_app_namespaces():
    from plugin.scripting.host_rpc import _format_script_api_catalog_cached, format_script_api_catalog

    _format_script_api_catalog_cached.cache_clear()
    catalog = format_script_api_catalog(["writer", "calc", "draw"])
    assert "writer:\n" in catalog
    assert "calc:\n" in catalog
    assert "draw:\n" in catalog
    assert "wa.writer.apply_content(" in catalog
    assert "wa.calc.read_range(" in catalog
    assert "wa.draw.get_deck_info(" in catalog


def test_color_namespace_in_help_catalog_and_api():
    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import _format_script_api_catalog_cached, format_script_api_catalog

    _format_script_api_catalog_cached.cache_clear()
    lerp_help = api.help("color.lerp")
    assert "wa.color.lerp(" in lerp_help
    assert "interpolate" in lerp_help.lower()
    assert "color:" in api.help()

    catalog = format_script_api_catalog(["shapes"])
    assert "wa.color.lerp(" in catalog
    assert api.color.lerp("red", "blue", 0.5) == "#800080"


def test_image_get_array_in_help_and_catalog():
    import plugin.scripting.writeragent_api as api
    from plugin.scripting.host_rpc import (
        _format_script_api_catalog_cached,
        format_script_api_catalog,
        format_script_api_help,
    )

    _format_script_api_catalog_cached.cache_clear()
    help_text = api.help("image.get_array")
    assert "wa.image.get_array(" in help_text
    catalog = format_script_api_catalog(["core"])
    assert "wa.image.get_array(" in catalog
    filtered = format_script_api_help(allowed_tools=frozenset({"document_list_open"}))
    assert "get_array" not in filtered


def test_wa_help_shape_namespace_without_live_doc_points_to_page_get_info():
    import plugin.scripting.writeragent_api as api

    shape_help = api.help("shape")
    assert "wa.page.get_info()" in shape_help


def test_format_script_api_help_prepends_shape_header_only_for_shape_and_page():
    from plugin.scripting.host_rpc import format_script_api_help

    header = (
        "Document canvas (Writer): page style 'Letter'; paper 21590 x 27940 (portrait); "
        "margins L/R/T/B 2540/2540/2540/2540 (1/100 mm); printable area 16510 x 22860 (1/100 mm)."
    )
    calls = 0

    def _provider() -> str:
        nonlocal calls
        calls += 1
        return header

    for help_arg in (None, "shape", "shape.upsert", "page.get_info"):
        res = format_script_api_help(help_arg, shape_header=_provider)
        assert res.startswith("Document canvas (Writer): page style 'Letter';")
        assert "21590 x 27940" in res
        assert "2540/2540/2540/2540" in res
        assert "printable area 16510 x 22860" in res
    assert calls == 4

    calc_res = format_script_api_help("calc.read_range", shape_header=_provider)
    assert calc_res.startswith("wa.calc.read_range(")
    assert "Document canvas" not in calc_res
    assert calls == 4


def test_wa_help_execute_tool_wires_live_shape_header(monkeypatch):
    from unittest.mock import MagicMock

    import plugin.doc.specialized_shapes_context as shapes_ctx
    import plugin.scripting.host_rpc as host_rpc

    monkeypatch.setattr(host_rpc, "get_ctx", lambda: object())
    monkeypatch.setattr(host_rpc, "_script_target_doc", lambda _ctx, _sid: object())
    monkeypatch.setattr(
        shapes_ctx,
        "format_shapes_canvas_context",
        MagicMock(return_value=" Document canvas (Writer): page style 'Letter'; paper 21590 x 27940."),
    )

    res = host_rpc.execute_tool("writeragent_help", {"name": "shape.upsert"})
    assert res.startswith("Document canvas (Writer): page style 'Letter';")
    assert "wa.shape.upsert(" in res

    monkeypatch.setattr(
        shapes_ctx,
        "format_shapes_canvas_context",
        MagicMock(side_effect=RuntimeError("ordinary UNO read failure")),
    )
    fallback = host_rpc.execute_tool("writeragent_help", {"name": "shape.upsert"})
    assert fallback.startswith("wa.shape.upsert(")


@pytest.mark.parametrize("exc_cls", [RuntimeError, TimeoutError])
def test_wa_help_execute_tool_falls_back_when_main_call_fails(monkeypatch, exc_cls):
    import plugin.scripting.host_rpc as host_rpc

    monkeypatch.setattr(host_rpc, "get_ctx", lambda: object())

    def _fail(_fn):
        raise exc_cls("marshal refused")

    monkeypatch.setattr(host_rpc.main, "call", _fail)

    res = host_rpc.execute_tool("writeragent_help", {"name": "shape.upsert"})
    assert res.startswith("wa.shape.upsert(")

    listing = host_rpc.execute_tool("writeragent_help", {})
    assert "Available wa.<namespace>.<method> APIs" in listing


def test_structural_catalog_lists_section_iteration():
    from plugin.scripting.host_rpc import _format_script_api_catalog_cached, format_script_api_catalog

    _format_script_api_catalog_cached.cache_clear()
    catalog = format_script_api_catalog(["structural"])
    assert "structural:" in catalog
    structural_block = catalog.split("structural:", 1)[1]
    assert "for item in wa.section" in structural_block
    assert "\nwa.section[name]\n" in structural_block
