# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Smolagents Model that forwards LLM calls to the LibreOffice host."""

from __future__ import annotations

from typing import Any, Callable

from plugin.contrib.smolagents.models import (
    ChatMessage,
    Model,
    TokenUsage,
    get_clean_message_list,
    get_tool_json_schema,
    remove_content_after_stop_sequences,
    tool_role_conversions,
)
from plugin.ppt_master.venv.ipc import rpc_llm


class HostRpcModel(Model):
    """Venv-side model: HTTP/auth on host via llm_request IPC."""

    model_id: str | None
    max_tokens: int
    _status_callback: Callable[[str], Any] | None

    def __init__(self, *, model_id: str | None, max_tokens: int, status_callback: Callable[[str], Any] | None = None) -> None:
        super().__init__()
        self.model_id = model_id
        self.max_tokens = max_tokens
        self._status_callback = status_callback

    def generate(
        self,
        messages: Any,
        stop_sequences: list[str] | None = None,
        response_format: dict[str, str] | None = None,
        tools_to_call_from: Any = None,
        **kwargs: Any,
    ) -> ChatMessage:
        del response_format, kwargs
        status_callback = self._status_callback
        if status_callback:
            from plugin.framework.errors import best_effort

            best_effort(lambda: status_callback("Thinking..."), "ppt-master status callback")

        # Smol stores tool history as tool-call / tool-response. Convert those
        # roles the same way Model._prepare_completion_kwargs does; the Anthropic
        # shim skips the unconverted roles and the model would miss tool results.
        # The host reads this frame with an unpickler that allows builtins only
        # (_SafeUnpickler, plugin/framework/ipc.py).
        msg_dicts = [
            {**m, "role": m["role"].value}
            for m in get_clean_message_list(list(messages), role_conversions=tool_role_conversions)
        ]

        tools = None
        if tools_to_call_from:
            tools = [get_tool_json_schema(t) for t in tools_to_call_from]

        result = rpc_llm(
            messages=msg_dicts,
            tools=tools,
            model=self.model_id,
            max_tokens=self.max_tokens,
        )
        content = result.get("content") or ""
        if stop_sequences is not None:
            trimmed = remove_content_after_stop_sequences(content, stop_sequences)
            if trimmed is not None:
                content = trimmed

        usage = result.get("usage") or {}
        token_usage = (
            TokenUsage(input_tokens=usage.get("prompt_tokens", 0), output_tokens=usage.get("completion_tokens", 0))
            if usage
            else None
        )
        return ChatMessage.from_dict(
            {
                "role": result.get("role", "assistant"),
                "content": content,
                "tool_calls": result.get("tool_calls"),
                "finish_reason": result.get("finish_reason"),
            },
            raw=result,
            token_usage=token_usage,
        )
