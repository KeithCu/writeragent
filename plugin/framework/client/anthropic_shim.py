# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Anthropic native API provider shim."""

from __future__ import annotations

import json
import logging
from typing import Any

from plugin.framework.errors import NetworkError
from plugin.framework.i18n import _
from plugin.framework.url_utils import is_http_url
from .shim_helpers import (
    TRUNCATED_FINISH_REASONS,
    dict_parts,
    is_snapshot_block,
    normalize_usage,
    system_text,
    annotate_anthropic_cache,
    fold_trailing_user_message,
    split_snapshot_text,
    tool_call_delta,
)
from .base_provider_shim import (
    OUR_EFFORTS,
    BaseProviderShim,
    coerce_raw_b64,
    effort_payload,
    inline_image_mime,
)

log = logging.getLogger(__name__)


def _anthropic_image_block(image_url: Any) -> dict[str, Any] | None:
    """Turn an OpenAI image part into an Anthropic image block.

    ``image_url`` is ``{"url": ...}`` or a bare string.
    Invalid data URLs with no comma return None. Accepts data URLs and http(s) URLs.
    """
    if isinstance(image_url, dict):
        url = image_url.get("url", "")
        url_val = url if isinstance(url, str) else ""
    elif isinstance(image_url, str):
        url_val = image_url
    else:
        return None
    if not url_val:
        return None
    if is_http_url(url_val):
        return {"type": "image", "source": {"type": "url", "url": url_val}}
    if not url_val.startswith("data:"):
        return None
    if "," not in url_val:
        log.warning("Anthropic image data URL has no comma; skipping image part")
        return None
    data = coerce_raw_b64(url_val)
    if not data:
        return None
    return {"type": "image", "source": {"type": "base64", "media_type": inline_image_mime(url_val), "data": data}}


def _anthropic_tool_def(tool: Any) -> dict[str, Any] | None:
    """Accept an OpenAI tool wrapper or a flat Anthropic tool dict.

    Chat sends ``{"type":"function","function":{name,description,parameters}}``.
    The name is read from ``function`` when that wrapper is present, otherwise
    from the tool dict itself.
    """
    if not isinstance(tool, dict):
        return None
    fn = tool.get("function")
    src = fn if isinstance(fn, dict) else tool
    name = src.get("name")
    if not isinstance(name, str) or not name:
        return None
    schema = src.get("input_schema")
    if not isinstance(schema, dict):
        schema = src.get("parameters")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    description = src.get("description") or ""
    return {"name": name, "description": description, "input_schema": schema}


def _parse_tool_input(args: Any) -> dict[str, Any] | None:
    """Parse tool arguments into an object. Never substitute ``{}`` for bad JSON.

    An empty object would look like a successful call with no arguments.
    ``None`` means the tool_use must be omitted.
    """
    if isinstance(args, dict):
        return args
    if not isinstance(args, str):
        log.warning("Anthropic tool arguments were not JSON; omitting tool_use")
        return None
    if not args.strip():
        return {}
    try:
        parsed = json.loads(args)
    except json.JSONDecodeError:
        log.warning("Anthropic tool arguments were not valid JSON; omitting tool_use")
        return None
    if not isinstance(parsed, dict):
        log.warning("Anthropic tool arguments JSON was not an object; omitting tool_use")
        return None
    return parsed


def _convert_tool_call(tc: dict[str, Any]) -> dict[str, Any] | None:
    """One OpenAI tool call as an Anthropic ``tool_use`` block, or None to skip.

    The caller records a non-empty id when this returns None so the matching
    tool result is dropped. An empty id is not recorded: it is not a real
    ``tool_use`` id.
    """
    raw_fn = tc.get("function")
    fn = raw_fn if isinstance(raw_fn, dict) else {}
    name = fn.get("name")
    tc_id = tc.get("id")
    if not isinstance(name, str) or not name:
        return None
    if not isinstance(tc_id, str) or not tc_id:
        return None
    if "arguments" not in fn:
        return None
    args_obj = _parse_tool_input(fn.get("arguments"))
    if args_obj is None:
        return None
    return {"type": "tool_use", "id": tc_id, "name": name, "input": args_obj}


def _convert_parts(content: Any, *, allow_images: bool) -> list[dict[str, Any]]:
    """OpenAI content to Anthropic text and image blocks. Empty text is omitted.

    A string becomes one text block. Assistant turns that already carry
    ``tool_use`` pass ``allow_images=False`` so only the text beside the call
    is kept. Plain user messages that are a bare string do not use this helper;
    ``_convert_messages`` wraps them in a single ``text`` block directly.
    """
    blocks: list[dict[str, Any]] = []
    if isinstance(content, list):
        for part in dict_parts(content):
            if part.get("type") == "text":
                text = part.get("text", "")
                if text:
                    blocks.append({"type": "text", "text": text})
            elif allow_images and part.get("type") == "image_url":
                image_block = _anthropic_image_block(part.get("image_url"))
                if image_block is not None:
                    blocks.append(image_block)
        return blocks
    if content:
        text = content if isinstance(content, str) else str(content)
        blocks.append({"type": "text", "text": text})
    return blocks


def _append_tool_result(converted: list[dict[str, Any]], block: dict[str, Any]) -> None:
    """Attach ``block`` to the open user tool_result message, or start one.

    The chat loop stores one message per tool call. Anthropic requires every
    tool_result for one assistant turn in a single user message before any
    trailing snapshot text blocks; a separate user message per result is a 400.
    """
    prev = converted[-1] if converted else None
    prev_content = prev.get("content") if isinstance(prev, dict) else None
    if isinstance(prev, dict) and prev.get("role") == "user" and isinstance(prev_content, list) and prev_content:
        insert_at = 0
        while insert_at < len(prev_content) and isinstance(prev_content[insert_at], dict) and prev_content[insert_at].get("type") == "tool_result":
            insert_at += 1
        if insert_at > 0 and all(is_snapshot_block(part) for part in prev_content[insert_at:]):
            prev_content.insert(insert_at, block)
            return
    converted.append({"role": "user", "content": [block]})


def _convert_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """OpenAI-shaped chat messages to ``(system text, Anthropic messages)``."""
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    dropped_tool_ids: set[str] = set()

    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")

        if role in ("system", "developer"):
            # Join every system message in order so date, dev and instruction
            # messages all reach ``system``. ``developer`` is OpenAI's system
            # stand-in; Anthropic has no such role and rejects it with HTTP 400.
            text = system_text(content)
            if text:
                system_parts.append(text)
            continue

        if role == "tool":
            tool_use_id = m.get("tool_call_id")
            # A tool name is not a tool_use id, and Anthropic rejects one in
            # ``tool_use_id`` with HTTP 400. A result without an id is dropped
            # the same way an orphan id is dropped.
            if not isinstance(tool_use_id, str) or not tool_use_id:
                log.warning("Anthropic tool result has no tool_call_id; dropping it")
                continue
            if tool_use_id in dropped_tool_ids:
                continue
            body_content, snap = split_snapshot_text(content)
            result_block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": _convert_parts(body_content, allow_images=True)}
            _append_tool_result(converted, result_block)
            if snap:
                converted[-1]["content"].append({"type": "text", "text": snap})
            continue

        tool_calls = m.get("tool_calls")
        if tool_calls:
            anth_content = _convert_parts(content, allow_images=False)
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tool_block = _convert_tool_call(tc)
                    if tool_block is None:
                        # Only a non-empty string id can match a later tool_call_id.
                        tc_id = tc.get("id")
                        if isinstance(tc_id, str) and tc_id:
                            dropped_tool_ids.add(tc_id)
                        continue
                    # A later valid call may reuse an id that an earlier turn dropped.
                    dropped_tool_ids.discard(tool_block["id"])
                    anth_content.append(tool_block)
            if anth_content:
                converted.append({"role": "assistant", "content": anth_content})
            continue

        if role == "user":
            user_parts: list[dict[str, Any]]
            if isinstance(content, list):
                user_parts = _convert_parts(content, allow_images=True)
            else:
                user_parts = [{"type": "text", "text": str(content or "")}]
            converted.append({"role": "user", "content": user_parts})
            continue

        if role == "assistant":
            if isinstance(content, list):
                asst_parts = _convert_parts(content, allow_images=True)
                if asst_parts:
                    converted.append({"role": "assistant", "content": asst_parts})
            else:
                asst_text = str(content or "")
                if asst_text:
                    converted.append({"role": "assistant", "content": asst_text})
            continue

        # ``function`` and any other role are not valid in messages[].
        # Coercing them to user would present tool plumbing as a question.
        log.warning("Anthropic shim skipping unsupported role %r", role)

    converted = fold_trailing_user_message(converted)
    return "\n\n".join(system_parts), converted


# OpenAI-style finish_reason values the tool loop already understands.
# Unknown Anthropic reasons pass through so a new API value is not hidden.
_ANTHROPIC_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    # Anthropic documents this stop reason as a truncated response: https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}

# Older models that reject thinking {"type": "adaptive"} with HTTP 400 ("adaptive thinking is
# not supported on this model"). Exists only for these legacy models and can be deleted once
# they are dropped; every model after Claude Opus 4.5 accepts adaptive.
# https://platform.claude.com/docs/en/build-with-claude/thinking-troubleshooting
# IDs: https://platform.claude.com/docs/en/about-claude/model-deprecations
_NO_ADAPTIVE_THINKING = (
    "claude-3-",
    "claude-opus-4-0",
    "claude-opus-4-2025",
    "claude-sonnet-4-0",
    "claude-sonnet-4-2025",
    "claude-opus-4-1",
    "claude-opus-4-5",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
)


def _map_anthropic_finish_reason(reason: Any) -> str | None:
    """Map an Anthropic ``stop_reason`` onto the finish_reason the tool loop checks."""
    if not isinstance(reason, str) or not reason:
        return None
    return _ANTHROPIC_FINISH_REASONS.get(reason, reason)


def _tool_calls_from_content_blocks(
    content_parts: list[dict[str, Any]],
    finish_reason: str | None = None,
) -> list[dict[str, Any]]:
    """Sync ``tool_use`` blocks as OpenAI tool calls. Unpairable blocks are skipped.

    Tool use id must be a non-empty string. When ``finish_reason`` is ``"length"`` or
    ``"content_filter"`` and the last content block is a ``tool_use``, emit ``""`` as its
    arguments so the caller's cut-off check refuses it regardless of what partial ``input``
    the API returned.
    https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons
    """
    tool_calls: list[dict[str, Any]] = []
    last_index = len(content_parts) - 1
    truncated = finish_reason in TRUNCATED_FINISH_REASONS
    for idx, part in enumerate(content_parts):
        if part.get("type") != "tool_use":
            continue
        name = part.get("name")
        if not isinstance(name, str) or not name:
            continue
        tc_id = part.get("id")
        if not isinstance(tc_id, str) or not tc_id:
            log.warning("Anthropic tool_use has no id; omitting it")
            continue
        if truncated and idx == last_index:
            arguments = ""
        else:
            raw_input = part.get("input")
            if raw_input is None:
                raw_input = {}
            elif not isinstance(raw_input, dict):
                log.warning("Anthropic tool_use input was not an object; omitting it")
                continue
            arguments = json.dumps(raw_input)
        tool_calls.append({"id": tc_id, "type": "function", "function": {"name": name, "arguments": arguments}})
    return tool_calls


def _thinking_text(content_parts: list[dict[str, Any]]) -> str | None:
    """Join sync thinking blocks. The stream path already returns thinking_delta."""
    parts = [text for part in content_parts if part.get("type") == "thinking" and isinstance(text := part.get("thinking"), str) and text]
    return "\n\n".join(parts) if parts else None


class AnthropicShim(BaseProviderShim):
    """Shim for Anthropic native Messages API."""

    def keeps_tool_images(self, model_name: str | None, tools: list[dict[str, Any]] | None) -> bool:
        """A ``tool_result`` block may hold image blocks.

        https://platform.claude.com/docs/en/api/messages
        """
        return True

    def build_chat_request(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float | None,
        tools: list[dict[str, Any]] | None,
        stream: bool,
        model_name: str | None,
        response_format: dict[str, Any] | None,
        chat_extra: dict[str, Any] | None = None,
        tool_choice: str | None = None,
        *,
        cache_session_id: str | None = None,
    ) -> tuple[str, str, bytes, dict[str, str]]:
        # Anthropic Messages has no routing-key field (prompt caching uses explicit
        # cache_control breakpoints instead). It accepts previous_message_id under
        # diagnostics to report cache hit/miss metadata against a prior turn. Top-level
        # automatic cache_control is omitted because it would place the breakpoint on the
        # trailing document snapshot (see docs/chat/chat-prompt-caching.md).
        endpoint = self.client.endpoint()
        url = f"{endpoint}/v1/messages"
        model = model_name.strip() if isinstance(model_name, str) else ""
        # Model must be explicitly configured.
        if not model:
            raise NetworkError(_("Anthropic model is not set. Choose a model in Settings."), code="BAD_REQUEST")
        level = self.requested_effort_level(chat_extra)
        # Default (no effort chosen) means adaptive thinking at the model's default effort,
        # which is the rule for Claude direct and via OpenRouter; explicit levels (low..max)
        # pair thinking with output_config.effort. minimal (grammar and language detection) and none mean the caller
        # wants thinking minimised, so no thinking field is sent. Legacy models reject adaptive.
        thinking = (level == "" or level in OUR_EFFORTS) and not model.startswith(_NO_ADAPTIVE_THINKING)
        system_msg, converted = _convert_messages(messages)
        converted_tools = [tool_def for tool_def in (_anthropic_tool_def(t) for t in tools) if tool_def] if tools else []
        # Non-streaming multi-turn requests with tools (such as smol_agent delegates) omit the
        # trailing document snapshot, so mark the latest user/tool-result block to cache prior
        # turns. Require len >= 2 and tools so single-turn calls and tool-less wrap-up requests
        # (provide_final_answer) do not pay a cache write that nothing reads.
        converted = annotate_anthropic_cache(
            converted,
            mark_last_turn=not stream and len(converted) >= 2 and bool(converted_tools),
        )
        data: dict[str, Any] = {"model": model, "messages": converted, "max_tokens": max_tokens, "stream": stream}
        # plugin/framework/client/auth.py sends anthropic-version 2023-06-01, where temperature
        # is incompatible with thinking (https://platform.claude.com/docs/en/build-with-claude/thinking),
        # so thinking wins over the temperature setting when active.
        if temperature is not None and not thinking:
            data["temperature"] = max(0.0, min(1.0, temperature))
        # Anthropic has no OpenAI response_format field. A json_object grammar
        # call would go out as free text, so one system line is the hint.
        if isinstance(response_format, dict) and response_format.get("type") == "json_object":
            hint = "Respond with a single JSON object and no other text."
            system_msg = f"{system_msg}\n\n{hint}" if system_msg else hint
        if system_msg:
            # A 1-hour breakpoint on system covers both tools and system instructions
            # because Anthropic caches tools before system in prefix order. A 1-hour
            # breakpoint must sit before any 5-minute breakpoint; reversing the order
            # makes a 1-hour miss ignore an earlier 5-minute hit.
            data["system"] = [{"type": "text", "text": system_msg, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
        if converted_tools:
            if not system_msg:
                # When system text is omitted, mark the last tool with 1-hour TTL
                # so the tools prefix is still cached with the long TTL. When system
                # text is present, tools remain unmarked because the system marker covers them.
                converted_tools[-1]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
            data["tools"] = converted_tools
            if tool_choice == "none":
                data["tool_choice"] = {"type": "none"}
            elif not self.parallel_tool_calls():
                # Anthropic's one-call-per-reply switch lives inside tool_choice, not at the top level.
                # Type auto is the default and is accepted with thinking on
                # (https://platform.claude.com/docs/en/agents-and-tools/tool-use/parallel-tool-use,
                # .../tool-use/define-tools).
                data["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        prev_id = self.client.anthropic_previous_message_id(cache_session_id)
        data["diagnostics"] = {"previous_message_id": prev_id}
        # effort_payload sends only documented Anthropic levels and logs anything else, including none.
        data.update(effort_payload("anthropic", level))
        # Summarized display shows thinking text on models whose default is omitted. Thinking
        # blocks are never sent back (see docs/chat/chat-prompt-caching.md).
        if thinking:
            data["thinking"] = {"type": "adaptive", "display": "summarized"}

        return self._post(url, data)

    def parse_response_chunk(self, chunk: dict[str, Any], stream_state: dict[str, Any] | None = None) -> tuple[str, str | None, str | None, dict[str, Any]]:
        msg_type = chunk.get("type", "")
        content = ""
        finish_reason = None
        thinking = None
        delta: dict[str, Any] = {}
        indexes = stream_state.setdefault("_stream_tool_indexes", {}) if stream_state is not None else {}

        if msg_type == "message_start":
            indexes.clear()
            # input_tokens live under message.usage, not on the event, so they
            # are normalized here and returned as a usage delta.
            message = chunk.get("message")
            usage = normalize_usage(message.get("usage") if isinstance(message, dict) else None)
            if usage:
                delta = {"usage": usage}
        elif msg_type == "content_block_start":
            block = chunk.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_delta = tool_call_delta(chunk.get("index"), arguments="", indexes=indexes, tool_id=block.get("id"), name=block.get("name") or "")
                if tool_delta:
                    delta = tool_delta
        elif msg_type == "content_block_delta":
            raw_delta = chunk.get("delta")
            d: dict[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}
            if d.get("type") == "text_delta" and (content := d.get("text") or ""):
                delta = {"content": content}
            elif d.get("type") == "thinking_delta" and (thinking := d.get("thinking") or ""):
                # text_delta maps onto content. Extended-thinking chunks use the
                # same return slot the OpenAI shim already calls thinking.
                # signature_delta stays ignored.
                delta = {"thinking": thinking}
            elif d.get("type") == "input_json_delta":
                # partial_json is a fragment. accumulate_delta concatenates
                # function.arguments across chunks that share an index.
                partial = d.get("partial_json") or ""
                tool_delta = tool_call_delta(chunk.get("index"), arguments=partial if isinstance(partial, str) else str(partial), indexes=indexes)
                if tool_delta:
                    delta = tool_delta
        elif msg_type == "message":
            # SYNC response.
            content_parts = dict_parts(chunk.get("content", []))
            content = "".join([p.get("text", "") for p in content_parts if p.get("type") == "text"])
            thinking = _thinking_text(content_parts)
            finish_reason = _map_anthropic_finish_reason(chunk.get("stop_reason"))
            tool_calls = _tool_calls_from_content_blocks(content_parts, finish_reason)
            delta = {"role": "assistant", "content": content}
            # Surface thinking under reasoning matching the stream path.
            if thinking:
                delta["reasoning"] = thinking
            if tool_calls:
                delta["tool_calls"] = tool_calls
        elif msg_type == "message_delta":
            raw_delta = chunk.get("delta")
            if isinstance(raw_delta, dict):
                finish_reason = _map_anthropic_finish_reason(raw_delta.get("stop_reason"))
            # Top-level usage is the cumulative output count. Normalize it here
            # so the stream loop does not forward raw output_tokens only.
            usage = normalize_usage(chunk.get("usage"))
            if usage:
                delta = {"usage": usage}
        # message_stop carries no stop_reason. The stream loop keeps the
        # last non-empty reason, and Anthropic sends stop_reason on
        # message_delta then this bare event. Returning "stop" here would
        # overwrite max_tokens / tool_use, so a truncated reply looks
        # finished. Leave the reason unset.
        return content, finish_reason, thinking, delta

    def parse_sync_response(self, response_data: dict[str, Any]) -> tuple[str, str | None, list[dict[str, Any]] | None, dict[str, Any], list[str], dict[str, Any]]:
        content, finish_reason, _thinking, delta = self.parse_response_chunk(response_data, {})
        tool_calls = delta.get("tool_calls")
        usage = normalize_usage(response_data.get("usage"))
        return content, finish_reason, tool_calls, usage, [], delta
