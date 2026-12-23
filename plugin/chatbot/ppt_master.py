# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""PPT-Master sidebar sub-agent (Impress/Draw only; venv-hosted smol loop)."""

from __future__ import annotations

from typing import Any, Callable, TYPE_CHECKING

from plugin.chatbot.sub_agent_tools import SubAgentSessionToolBase, session_tool_parameters
from plugin.chatbot.tool_loop_state import format_running_tool_line
from plugin.framework.logging import format_tool_args_for_thinking

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


def _run_ppt_master_venv_agent(
    ctx: ToolContext,
    *,
    query: str = "",
    history_text: str | None = None,
    topic: str | None = None,
) -> dict[str, Any]:
    from plugin.framework.errors import user_stopped_payload
    from plugin.framework.send_cancellation import is_cancelled
    from plugin.ppt_master.venv.host import run_ppt_master_venv_turn
    from plugin.ppt_master.venv.ipc import PPT_MASTER_STOPPED_MSG
    from plugin.scripting.session_manager import ppt_master_session_id

    status_callback = ctx.status_callback
    append_thinking_callback = ctx.append_thinking_callback
    scope = ctx.send_cancellation

    if status_callback:
        status_callback("PPT-Master...")

    from plugin.framework.uno_context import get_active_document, get_ctx
    from plugin.framework.queue_executor import main

    # The tool runs on a background thread (is_async=True). ctx.doc and
    # get_active_document() are main-thread-only; main.run keeps
    # that access on VCL.
    def _resolve_session() -> str:
        uno_doc = ctx.doc if hasattr(ctx.doc, "getURL") else get_active_document(get_ctx())
        return ppt_master_session_id(uno_doc)

    session_id = main.run(_resolve_session)

    def on_worker_event(event: dict[str, Any]) -> None:
        kind = event.get("kind")
        if kind == "status" and status_callback:
            text = event.get("text")
            if text:
                status_callback(str(text))
        elif kind == "tool" and append_thinking_callback:
            safe_args = format_tool_args_for_thinking(event.get("arguments", ""))
            append_thinking_callback(format_running_tool_line(event.get("name"), safe_args))
        elif kind == "thinking" and append_thinking_callback:
            text = event.get("text")
            if text:
                append_thinking_callback(str(text))

    if is_cancelled(scope):
        return user_stopped_payload(PPT_MASTER_STOPPED_MSG)

    return run_ppt_master_venv_turn(
        query=query,
        history_text=history_text,
        topic=topic,
        model=None,
        session_id=session_id,
        on_worker_event=on_worker_event,
        cancel=scope,
    )


class PptMasterSessionTool(SubAgentSessionToolBase):
    name: str | None = "ppt_master_session"
    description: str = "PPT-Master presentation workflow sub-agent (venv worker + host UNO export)."
    agent_label: str = "PPT-Master"
    runner: Callable[..., dict[str, Any]] | None = staticmethod(_run_ppt_master_venv_agent)
    parameters: dict[str, Any] | None = session_tool_parameters(
        "Original deck topic.",
        query_description="User message.",
        history_description="Prior conversation.",
    )
