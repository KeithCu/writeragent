# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Real-socket LLM SSE stream simulator for fuzzing ``LlmClient``.

Generates deterministic replies from a seed across three wire dialects
(Chat Completions, Anthropic Messages, OpenAI Responses), encodes them with
varied SSE/HTTP/TCP framing and split UTF-16 surrogates, and injects socket
closes, TCP resets (``SO_LINGER`` 0), or mid-stream silence at exact wire
byte offsets.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import random
import socket
import threading
from typing import Any
from unittest.mock import MagicMock, patch

from plugin.framework.client.anthropic_shim import AnthropicShim
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.client.openai_shim import OpenAIShim
from plugin.framework.client.request_controls import (
    RequestPacer,
    reset_host_pacing_for_tests,
    reset_local_unverified_hosts_for_tests,
)
from plugin.framework.send_cancellation import SendCancellation
from tests.harness.compute_raw_client import reset_socket

DIALECTS: tuple[str, ...] = ("chat_completions", "anthropic", "responses")
FRAMINGS: tuple[str, ...] = ("chunked", "content_length", "close")

_NORMAL_WORDS: tuple[str, ...] = (
    "alpha",
    "bravo",
    "clause",
    "draft",
    "section",
    "value",
    "hello",
    "world",
    "delta",
    "omega",
    "item",
    "note",
    "text",
    "line",
)

_EMOJI_WORDS: tuple[str, ...] = (
    "😀",
    "🎉",
    "🚀",
    "🔥",
    "🧑‍💻",
)

# Non-whitespace awkward words that never trigger <think>, </think>, <tool_call>, or <|...|>.
_AWKWARD_NONWS_WORDS: tuple[str, ...] = (
    *_EMOJI_WORDS,
    "e\u0301",
    "n\u0303",
    "a\u0308\u0323",
    "<b>",
    "</b>",
    "<thi",
    "data: x",
    "[DONE]",
    "{",
    'a"b',
    '"quoted"',
    r"c:\path\n",
    "\\\\",
)

# Interior-only awkward whitespace words (placed only between non-whitespace boundaries
# so strip_think_tags's .strip() matches raw streamed callback text).
_AWKWARD_WS_WORDS: tuple[str, ...] = (
    "\u2028",
    "\u0085",
    "\r\n",
)

_THINK_PREFIX_TAILS: tuple[str, ...] = ("<thi", "<th", "<")

_TOOL_NAMES: tuple[str, ...] = ("read_doc", "edit_cell", "search_text", "format_para")

SIM_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Simulated tool {name}",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "body": {"type": "string"},
                    "flag": {"type": "boolean"},
                },
            },
        },
    }
    for name in _TOOL_NAMES
]


@dataclass(frozen=True)
class ToolCallSpec:
    id: str
    name: str
    arguments: str
    cut_off: bool = False


@dataclass(frozen=True)
class ReplySpec:
    text: str
    thinking: str
    thinking_mode: str
    tool_calls: tuple[ToolCallSpec, ...]
    finish_reason: str
    usage: dict[str, int]
    usage_before_finish: dict[str, int]
    has_split_emoji: bool
    repeats_tool_id: bool
    expects_low_effort_retry: bool


@dataclass(frozen=True)
class _ChunkSpan:
    body_start: int
    body_end: int
    wire_header_start: int
    wire_data_start: int
    wire_end: int


@dataclass(frozen=True)
class WirePlan:
    seed: int
    dialect: str
    framing: str
    mode: str
    reply: ReplySpec
    wire_bytes: bytes
    header_end: int
    finish_payload_end: int
    finish_line_end: int
    usage_line_end: int | None
    cut_byte: int | None
    cut_in_http_chunk: bool
    cut_in_chunk_size_line: bool
    tcp_writes: tuple[int, ...]

    def describe(self) -> str:
        cut_info = "none"
        around = b""
        if self.cut_byte is not None:
            lo = max(0, self.cut_byte - 48)
            hi = min(len(self.wire_bytes), self.cut_byte + 48)
            around = self.wire_bytes[lo:hi]
            cut_info = (
                f"byte {self.cut_byte}/{len(self.wire_bytes)} "
                f"(in_chunk={self.cut_in_http_chunk}, in_size_line={self.cut_in_chunk_size_line}, "
                f"header_end={self.header_end}, "
                f"finish_payload_end={self.finish_payload_end}, finish_line_end={self.finish_line_end})"
            )
        return (
            f"seed={self.seed} dialect={self.dialect} framing={self.framing} mode={self.mode} "
            f"finish={self.reply.finish_reason} thinking_mode={self.reply.thinking_mode} "
            f"calls={len(self.reply.tool_calls)} cut={cut_info} around={around!r}"
        )


@dataclass
class ReceivedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    plan_index: int


def _has_surrogate(obj: Any) -> bool:
    if isinstance(obj, str):
        return any(0xD800 <= ord(ch) <= 0xDFFF for ch in obj)
    if isinstance(obj, dict):
        return any(_has_surrogate(k) or _has_surrogate(v) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_has_surrogate(item) for item in obj)
    return False


def _has_supplementary_char(text: str) -> bool:
    return any(ord(ch) > 0xFFFF for ch in text)


def _split_surrogate_pair(ch: str) -> tuple[str, str]:
    u16 = ch.encode("utf-16-be")
    hi = chr(int.from_bytes(u16[:2], "big"))
    lo = chr(int.from_bytes(u16[2:4], "big"))
    return hi, lo


def _pick_word(rng: random.Random, *, allow_ws: bool, allow_slash_lt: bool = True) -> str:
    roll = rng.random()
    if allow_ws and roll < 0.14:
        return rng.choice(_AWKWARD_WS_WORDS)
    if roll < 0.58:
        candidates = _AWKWARD_NONWS_WORDS
        if not allow_slash_lt:
            candidates = tuple(w for w in candidates if "</" not in w)
        return rng.choice(candidates)
    return rng.choice(_NORMAL_WORDS)


def _make_words(
    rng: random.Random,
    n_words: int,
    *,
    allow_slash_lt: bool = True,
    force_emoji: bool = False,
    end_with_think_prefix: bool = False,
) -> str:
    if n_words <= 0:
        return ""
    words: list[str] = []
    for idx in range(n_words):
        is_edge = idx == 0 or idx == n_words - 1
        words.append(_pick_word(rng, allow_ws=not is_edge, allow_slash_lt=allow_slash_lt))
    if force_emoji and not any(_has_supplementary_char(w) for w in words):
        pos = 0 if n_words == 1 else rng.randrange(n_words)
        words[pos] = rng.choice(_EMOJI_WORDS)
    if end_with_think_prefix:
        tail = rng.choice(_THINK_PREFIX_TAILS)
        if n_words == 1 and force_emoji:
            words.append(tail)
        else:
            words[-1] = tail
    return " ".join(words)


def _slice_pieces(rng: random.Random, text: str, *, split_emoji: bool) -> tuple[list[str], bool]:
    """Split *text* into 1..40 character pieces, optionally splitting one emoji's UTF-16 pair."""
    if not text:
        return [], False
    pieces: list[str] = []
    pos = 0
    while pos < len(text):
        step = rng.randint(1, 40)
        pieces.append(text[pos : pos + step])
        pos += step

    did_split_emoji = False
    if split_emoji:
        supp_positions = [
            (pi, ci)
            for pi, piece in enumerate(pieces)
            for ci, ch in enumerate(piece)
            if ord(ch) > 0xFFFF
        ]
        if supp_positions:
            pi, ci = rng.choice(supp_positions)
            piece = pieces[pi]
            hi, lo = _split_surrogate_pair(piece[ci])
            left = piece[:ci] + hi
            right = lo + piece[ci + 1 :]
            pieces[pi : pi + 1] = [left, right]
            did_split_emoji = True

    return pieces, did_split_emoji


def _encode_json_bytes(obj: Any, *, ensure_ascii: bool) -> bytes:
    # A lone surrogate cannot be encoded directly as UTF-8, so chunks carrying
    # a split UTF-16 half always serialize with ASCII \uXXXX escapes.
    effective_ascii = True if _has_surrogate(obj) else ensure_ascii
    return json.dumps(obj, ensure_ascii=effective_ascii, separators=(",", ":")).encode("utf-8")


def _make_tool_calls(
    rng: random.Random,
    seed: int,
    dialect: str,
    n_calls: int,
    *,
    cut_last_args: bool,
    ensure_ascii_args: bool,
) -> tuple[ToolCallSpec, ...]:
    calls: list[ToolCallSpec] = []
    id_prefix = "toolu" if dialect == "anthropic" else "call"
    for idx in range(n_calls):
        cid = f"{id_prefix}_{seed}_{idx}"
        name = rng.choice(_TOOL_NAMES)
        n_arg_words = rng.randint(2, 10)
        body_text = _make_words(rng, n_arg_words)
        payload: dict[str, Any] = {"target": f"item_{idx}", "body": body_text}
        if rng.random() < 0.4:
            payload["flag"] = bool(rng.randint(0, 1))
        full_args = json.dumps(payload, ensure_ascii=ensure_ascii_args)
        is_cut = cut_last_args and idx == n_calls - 1
        if is_cut:
            cut_at = 0 if rng.random() < 0.1 else rng.randint(1, len(full_args) - 1)
            args = full_args[:cut_at]
        else:
            args = full_args
        calls.append(ToolCallSpec(id=cid, name=name, arguments=args, cut_off=is_cut))
    return tuple(calls)


def _random_interstitial_lines(rng: random.Random, nl: bytes) -> list[bytes]:
    lines: list[bytes] = []
    roll = rng.random()
    if roll < 0.18:
        lines.append(rng.choice((b": keep-alive", b":", b": ping 1")) + nl)
    elif roll < 0.30:
        lines.append(f"id: evt-{rng.randint(1, 999)}".encode("ascii") + nl)
    elif roll < 0.38:
        lines.append(f"retry: {rng.choice((500, 1500, 3000))}".encode("ascii") + nl)
    elif roll < 0.46:
        lines.append(b"event: message" + nl)
    return lines


def _build_chat_completions_events(
    rng: random.Random,
    *,
    text: str,
    thinking: str,
    tool_calls: tuple[ToolCallSpec, ...],
    finish_reason: str,
    usage_full: dict[str, int],
    want_split_emoji: bool,
    force_repeat_tool_id: bool,
) -> tuple[list[tuple[str | None, Any, bool]], str, dict[str, int], dict[str, int], bool, bool]:
    """Return ``(events, thinking_mode, usage_expected, usage_before_finish, did_split_emoji, repeats_id)``.

    Each event tuple is ``(sse_event_name, payload_obj_or_str, is_finish_event)``.
    """
    role_mode = rng.choice(("own_alone", "own_empty", "own_null", "each", "never"))
    if thinking:
        thinking_mode = rng.choice(("reasoning", "reasoning_content", "reasoning_details", "think_tags"))
    else:
        thinking_mode = "none"

    finish_placement = rng.choice(("own_chunk", "last_chunk"))
    usage_placement = rng.choice(("separate_chunk", "on_last", "missing"))
    include_done = rng.random() >= 0.25

    content_extra_choices: tuple[Any, ...] = (None, "", "__omit__")

    def maybe_add_role(delta: dict[str, Any]) -> None:
        if role_mode == "each" and "role" not in delta:
            delta["role"] = "assistant"

    def maybe_add_empty_content(delta: dict[str, Any]) -> None:
        if "content" in delta:
            return
        extra = rng.choice(content_extra_choices)
        if extra != "__omit__":
            delta["content"] = extra

    chunks: list[dict[str, Any]] = []
    if role_mode == "own_alone":
        chunks.append({"choices": [{"index": 0, "delta": {"role": "assistant"}}]})
    elif role_mode == "own_empty":
        chunks.append({"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]})
    elif role_mode == "own_null":
        chunks.append({"choices": [{"index": 0, "delta": {"role": "assistant", "content": None}}]})

    did_split_emoji = False

    def split_with_budget(s: str, *, allow_split: bool) -> list[str]:
        nonlocal did_split_emoji
        pieces, did = _slice_pieces(rng, s, split_emoji=allow_split and want_split_emoji and not did_split_emoji)
        if did:
            did_split_emoji = True
        return pieces

    if thinking_mode == "think_tags":
        combined = f"<think>{thinking}</think>{text}"
        for piece in split_with_budget(combined, allow_split=True):
            delta: dict[str, Any] = {"content": piece}
            maybe_add_role(delta)
            chunks.append({"choices": [{"index": 0, "delta": delta}]})
    else:
        if thinking:
            for piece in split_with_budget(thinking, allow_split=True):
                delta = {}
                if thinking_mode == "reasoning":
                    delta["reasoning"] = piece
                elif thinking_mode == "reasoning_content":
                    delta["reasoning_content"] = piece
                else:
                    delta["reasoning_details"] = [{"type": "reasoning.text", "text": piece, "index": 0}]
                maybe_add_role(delta)
                maybe_add_empty_content(delta)
                chunks.append({"choices": [{"index": 0, "delta": delta}]})

        if text:
            for piece in split_with_budget(text, allow_split=True):
                delta = {"content": piece}
                maybe_add_role(delta)
                chunks.append({"choices": [{"index": 0, "delta": delta}]})

    repeats_id = False
    if tool_calls:
        if force_repeat_tool_id:
            tc_style = "fragments"
            frag_mode = "repeat"
        else:
            tc_style = rng.choice(("whole_with_index", "whole_no_index", "fragments"))
            frag_mode = rng.choice(("omit", "null", "empty", "repeat"))

        if tc_style in ("whole_with_index", "whole_no_index"):
            all_in_one = rng.random() < 0.5
            all_index_zero = tc_style == "whole_with_index" and len(tool_calls) > 1 and rng.random() < 0.35
            built_calls: list[dict[str, Any]] = []
            for idx, tc in enumerate(tool_calls):
                entry: dict[str, Any] = {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                if tc_style == "whole_with_index":
                    entry["index"] = 0 if all_index_zero else idx
                built_calls.append(entry)
            if all_in_one:
                delta = {"tool_calls": built_calls}
                maybe_add_role(delta)
                maybe_add_empty_content(delta)
                chunks.append({"choices": [{"index": 0, "delta": delta}]})
            else:
                for entry in built_calls:
                    delta = {"tool_calls": [entry]}
                    maybe_add_role(delta)
                    maybe_add_empty_content(delta)
                    chunks.append({"choices": [{"index": 0, "delta": delta}]})
        else:
            all_index_zero = len(tool_calls) > 1 and not force_repeat_tool_id and rng.random() < 0.35
            index_offset = 0 if all_index_zero else rng.choice((0, 0, 1))
            per_call_deltas: list[list[dict[str, Any]]] = []
            for idx, tc in enumerate(tool_calls):
                wire_idx = 0 if all_index_zero else (idx + index_offset)
                if force_repeat_tool_id and len(tc.arguments) >= 2:
                    mid = rng.randint(1, len(tc.arguments) - 1)
                    arg_pieces = [tc.arguments[:mid], tc.arguments[mid:]]
                else:
                    arg_pieces = split_with_budget(tc.arguments, allow_split=True) if tc.arguments else [""]
                if len(arg_pieces) >= 2 and frag_mode == "repeat":
                    repeats_id = True
                call_frags: list[dict[str, Any]] = []
                for f_idx, arg_piece in enumerate(arg_pieces):
                    if f_idx == 0:
                        frag: dict[str, Any] = {
                            "index": wire_idx,
                            "id": tc.id,
                            "type": "function" if rng.random() < 0.85 else None,
                            "function": {"name": tc.name, "arguments": arg_piece},
                        }
                    elif frag_mode == "omit":
                        frag = {"index": wire_idx, "function": {"arguments": arg_piece}}
                    elif frag_mode == "null":
                        frag = {
                            "index": wire_idx,
                            "id": None,
                            "type": None,
                            "function": {"name": None, "arguments": arg_piece},
                        }
                    elif frag_mode == "empty":
                        frag = {
                            "index": wire_idx,
                            "id": "",
                            "function": {"name": "", "arguments": arg_piece},
                        }
                    else:
                        frag = {
                            "index": wire_idx,
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": arg_piece},
                        }
                    call_frags.append(frag)
                per_call_deltas.append(call_frags)

            # All-index-0 parallel calls stream sequentially per call so continuation
            # fragments without id and held UTF-16 surrogates unambiguously target one call.
            # Interleaved distinct-index calls open in index order (0, 1, ...) because
            # _merge_indexed_tool_call appends new calls in arrival order.
            interleave = (not all_index_zero) and len(per_call_deltas) > 1 and rng.random() < 0.5
            if interleave:
                cursors = [0] * len(per_call_deltas)
                active_idxs = list(range(len(per_call_deltas)))
                while active_idxs:
                    eligible = [ci for ci in active_idxs if ci == 0 or cursors[ci - 1] > 0]
                    ci = rng.choice(eligible)
                    frag = per_call_deltas[ci][cursors[ci]]
                    cursors[ci] += 1
                    if cursors[ci] >= len(per_call_deltas[ci]):
                        active_idxs.remove(ci)
                    delta = {"tool_calls": [frag]}
                    maybe_add_role(delta)
                    maybe_add_empty_content(delta)
                    chunks.append({"choices": [{"index": 0, "delta": delta}]})
            else:
                for call_frags in per_call_deltas:
                    for frag in call_frags:
                        delta = {"tool_calls": [frag]}
                        maybe_add_role(delta)
                        maybe_add_empty_content(delta)
                        chunks.append({"choices": [{"index": 0, "delta": delta}]})

    # Chat completions: providers sometimes send finish_reason="stop" with tool calls,
    # which LlmClient remaps to "tool_calls".
    wire_finish = finish_reason
    if finish_reason == "tool_calls" and rng.random() < 0.25:
        wire_finish = "stop"

    if finish_placement == "last_chunk" and chunks:
        chunks[-1]["choices"][0]["finish_reason"] = wire_finish
        finish_chunk_idx = len(chunks) - 1
    else:
        fin_delta: dict[str, Any] = {}
        maybe_add_role(fin_delta)
        maybe_add_empty_content(fin_delta)
        chunks.append({"choices": [{"index": 0, "delta": fin_delta, "finish_reason": wire_finish}]})
        finish_chunk_idx = len(chunks) - 1

    events: list[tuple[str | None, Any, bool]] = []
    usage_expected: dict[str, int]
    usage_before_finish: dict[str, int]
    if usage_placement == "on_last":
        chunks[finish_chunk_idx]["usage"] = dict(usage_full)
        usage_expected = dict(usage_full)
        usage_before_finish = dict(usage_full)
    elif usage_placement == "separate_chunk":
        usage_expected = dict(usage_full)
        usage_before_finish = {}
    else:
        usage_expected = {}
        usage_before_finish = {}

    for idx, ch in enumerate(chunks):
        ch.setdefault("id", f"chatcmpl-sim-{idx}")
        ch.setdefault("model", "test-model")
        events.append((None, ch, idx == finish_chunk_idx))

    if usage_placement == "separate_chunk":
        events.append((None, {"id": "chatcmpl-sim-u", "model": "test-model", "choices": [], "usage": dict(usage_full)}, False))

    if include_done:
        events.append((None, "[DONE]", False))

    return events, thinking_mode, usage_expected, usage_before_finish, did_split_emoji, repeats_id


def _build_anthropic_events(
    rng: random.Random,
    *,
    seed: int,
    text: str,
    thinking: str,
    tool_calls: tuple[ToolCallSpec, ...],
    finish_reason: str,
    inp_tokens: int,
    out_tokens: int,
    want_split_emoji: bool,
) -> tuple[list[tuple[str | None, Any, bool]], dict[str, int], dict[str, int], bool]:
    events: list[tuple[str | None, Any, bool]] = []
    did_split_emoji = False

    def split_with_budget(s: str) -> list[str]:
        nonlocal did_split_emoji
        pieces, did = _slice_pieces(rng, s, split_emoji=want_split_emoji and not did_split_emoji)
        if did:
            did_split_emoji = True
        return pieces

    def maybe_ping() -> None:
        if rng.random() < 0.25:
            events.append(("ping", {"type": "ping"}, False))

    events.append(
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_sim_{seed}",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "usage": {"input_tokens": inp_tokens, "output_tokens": 1},
                },
            },
            False,
        )
    )
    maybe_ping()

    block_idx = 0
    if thinking:
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": block_idx, "content_block": {"type": "thinking", "thinking": ""}},
                False,
            )
        )
        for piece in split_with_budget(thinking):
            events.append(
                (
                    "content_block_delta",
                    {"type": "content_block_delta", "index": block_idx, "delta": {"type": "thinking_delta", "thinking": piece}},
                    False,
                )
            )
        events.append(
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": block_idx,
                    "delta": {"type": "signature_delta", "signature": f"sig_{seed}_{block_idx}"},
                },
                False,
            )
        )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": block_idx}, False))
        block_idx += 1
        maybe_ping()

    if text:
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": block_idx, "content_block": {"type": "text", "text": ""}},
                False,
            )
        )
        for piece in split_with_budget(text):
            events.append(
                (
                    "content_block_delta",
                    {"type": "content_block_delta", "index": block_idx, "delta": {"type": "text_delta", "text": piece}},
                    False,
                )
            )
            if rng.random() < 0.12:
                maybe_ping()
        events.append(("content_block_stop", {"type": "content_block_stop", "index": block_idx}, False))
        block_idx += 1

    for tc in tool_calls:
        events.append(
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": block_idx,
                    "content_block": {"type": "tool_use", "id": tc.id, "name": tc.name, "input": {}},
                },
                False,
            )
        )
        for piece in split_with_budget(tc.arguments):
            events.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": block_idx,
                        "delta": {"type": "input_json_delta", "partial_json": piece},
                    },
                    False,
                )
            )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": block_idx}, False))
        block_idx += 1
        maybe_ping()

    if finish_reason == "tool_calls":
        stop_reason = "tool_use"
    elif finish_reason == "length":
        stop_reason = rng.choice(("max_tokens", "model_context_window_exceeded"))
    else:
        stop_reason = rng.choice(("end_turn", "stop_sequence"))

    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": out_tokens},
            },
            True,
        )
    )
    events.append(("message_stop", {"type": "message_stop"}, False))

    usage = {
        "input_tokens": inp_tokens,
        "output_tokens": out_tokens,
        "prompt_tokens": inp_tokens,
        "completion_tokens": out_tokens,
    }
    return events, usage, dict(usage), did_split_emoji


def _build_responses_events(
    rng: random.Random,
    *,
    seed: int,
    text: str,
    thinking: str,
    tool_calls: tuple[ToolCallSpec, ...],
    finish_reason: str,
    inp_tokens: int,
    out_tokens: int,
    want_split_emoji: bool,
) -> tuple[list[tuple[str | None, Any, bool]], dict[str, int], dict[str, int], bool]:
    events: list[tuple[str | None, Any, bool]] = []
    did_split_emoji = False

    def split_with_budget(s: str) -> list[str]:
        nonlocal did_split_emoji
        pieces, did = _slice_pieces(rng, s, split_emoji=want_split_emoji and not did_split_emoji)
        if did:
            did_split_emoji = True
        return pieces

    events.append(
        (
            "response.created",
            {"type": "response.created", "response": {"id": f"resp_sim_{seed}", "model": "gpt-6", "status": "in_progress"}},
            False,
        )
    )

    out_idx = 0
    if thinking:
        delta_type = rng.choice(("response.reasoning_summary_text.delta", "response.reasoning_text.delta"))
        for piece in split_with_budget(thinking):
            events.append((delta_type, {"type": delta_type, "output_index": out_idx, "delta": piece}, False))
        out_idx += 1

    if text:
        delta_type = rng.choice(("response.output_text.delta", "response.content_part.delta"))
        for piece in split_with_budget(text):
            events.append((delta_type, {"type": delta_type, "output_index": out_idx, "delta": piece}, False))
        out_idx += 1

    for tc in tool_calls:
        events.append(
            (
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": out_idx,
                    "item": {"type": "function_call", "call_id": tc.id, "name": tc.name, "arguments": ""},
                },
                False,
            )
        )
        use_deltas = rng.random() < 0.65
        if use_deltas:
            for piece in split_with_budget(tc.arguments):
                events.append(
                    (
                        "response.function_call_arguments.delta",
                        {"type": "response.function_call_arguments.delta", "output_index": out_idx, "delta": piece},
                        False,
                    )
                )
        events.append(
            (
                "response.function_call_arguments.done",
                {"type": "response.function_call_arguments.done", "output_index": out_idx, "arguments": tc.arguments},
                False,
            )
        )
        events.append(
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": out_idx,
                    "item": {"type": "function_call", "call_id": tc.id, "name": tc.name, "arguments": tc.arguments},
                },
                False,
            )
        )
        out_idx += 1

    raw_usage = {"input_tokens": inp_tokens, "output_tokens": out_tokens}
    if finish_reason == "length":
        events.append(
            (
                "response.incomplete",
                {
                    "type": "response.incomplete",
                    "response": {
                        "id": f"resp_sim_{seed}",
                        "model": "gpt-6",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_output_tokens"},
                        "usage": raw_usage,
                    },
                },
                True,
            )
        )
    else:
        term_type = rng.choice(("response.completed", "response.completed", "response.done"))
        events.append(
            (
                term_type,
                {
                    "type": term_type,
                    "response": {
                        "id": f"resp_sim_{seed}",
                        "model": "gpt-6",
                        "status": "completed",
                        "usage": raw_usage,
                    },
                },
                True,
            )
        )

    usage = {
        "input_tokens": inp_tokens,
        "output_tokens": out_tokens,
        "prompt_tokens": inp_tokens,
        "completion_tokens": out_tokens,
    }
    return events, usage, dict(usage), did_split_emoji


def _pick_chunk_size(rng: random.Random) -> int:
    bucket = rng.random()
    if bucket < 0.45:
        return rng.randint(1, 32)
    if bucket < 0.80:
        return rng.randint(33, 400)
    return rng.randint(401, 5000)


def _pick_tcp_writes(rng: random.Random, total_len: int) -> tuple[int, ...]:
    if total_len <= 0:
        return ()
    profile = rng.choice(("tiny", "small", "mixed", "whole"))
    if profile == "whole":
        return (total_len,)
    sizes: list[int] = []
    remaining = total_len
    while remaining > 0:
        if profile == "tiny":
            step = rng.randint(1, 8)
        elif profile == "small":
            step = rng.randint(1, 96)
        else:
            step = rng.randint(1, max(1, remaining))
        step = min(step, remaining)
        sizes.append(step)
        remaining -= step
    return tuple(sizes)


def _frame_http_response(
    rng: random.Random,
    body_bytes: bytes,
    framing: str,
) -> tuple[bytes, int, list[_ChunkSpan]]:
    if framing == "chunked":
        header = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream; charset=utf-8\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"\r\n"
        )
        parts = [header]
        wire_pos = len(header)
        body_pos = 0
        spans: list[_ChunkSpan] = []
        while body_pos < len(body_bytes):
            sz = _pick_chunk_size(rng)
            piece = body_bytes[body_pos : body_pos + sz]
            size_hdr = f"{len(piece):x}\r\n".encode("ascii")
            chunk_hdr_start = wire_pos
            wire_data_start = wire_pos + len(size_hdr)
            chunk_wire_end = wire_data_start + len(piece) + 2
            parts.append(size_hdr)
            parts.append(piece)
            parts.append(b"\r\n")
            spans.append(
                _ChunkSpan(
                    body_start=body_pos,
                    body_end=body_pos + len(piece),
                    wire_header_start=chunk_hdr_start,
                    wire_data_start=wire_data_start,
                    wire_end=chunk_wire_end,
                )
            )
            body_pos += len(piece)
            wire_pos = chunk_wire_end
        parts.append(b"0\r\n\r\n")
        return b"".join(parts), len(header), spans

    if framing == "content_length":
        header = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream; charset=utf-8\r\n"
            + f"Content-Length: {len(body_bytes)}\r\n".encode("ascii")
            + b"\r\n"
        )
        return header + body_bytes, len(header), []

    header = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/event-stream; charset=utf-8\r\n"
        b"Connection: close\r\n"
        b"\r\n"
    )
    return header + body_bytes, len(header), []


def _body_offset_to_wire(offset: int, header_end: int, spans: Sequence[_ChunkSpan]) -> int:
    if not spans:
        return header_end + offset
    for span in spans:
        if offset <= span.body_end:
            return span.wire_data_start + (offset - span.body_start)
    return spans[-1].wire_end


def _is_inside_http_chunk(cut_byte: int, spans: Sequence[_ChunkSpan]) -> bool:
    for span in spans:
        if span.wire_header_start < cut_byte < span.wire_end:
            return True
    return False


def _is_in_chunk_size_line(cut_byte: int, spans: Sequence[_ChunkSpan]) -> bool:
    for span in spans:
        if span.wire_header_start < cut_byte < span.wire_data_start:
            return True
    return False


def _pick_cut_byte(
    rng: random.Random,
    *,
    mode: str,
    framing: str,
    wire_len: int,
    spans: Sequence[_ChunkSpan],
) -> tuple[int | None, bool, bool]:
    if mode == "whole":
        return None, False, False
    lo = (wire_len * 2) // 3 if mode == "cut_late" else 0
    hi = max(lo + 1, wire_len)
    if framing == "chunked" and spans:
        inside = [
            b
            for span in spans
            for b in range(max(lo, span.wire_header_start + 1), min(hi, span.wire_end))
        ]
        borders = [
            b
            for b in ([span.wire_header_start for span in spans] + [spans[-1].wire_end])
            if lo <= b < hi
        ]
        roll = rng.random()
        if roll < 0.5 and inside:
            cut = rng.choice(inside)
            return cut, True, _is_in_chunk_size_line(cut, spans)
        if roll < 0.9 and borders:
            return rng.choice(borders), False, False
    cut = rng.randrange(lo, hi)
    if framing == "chunked":
        return cut, _is_inside_http_chunk(cut, spans), _is_in_chunk_size_line(cut, spans)
    return cut, False, False


def build_wire_plan(
    seed: int,
    *,
    mode: str = "whole",
    dialect: str | None = None,
    force_split_emoji: bool = False,
    force_repeat_tool_id: bool = False,
    force_simple_followup: bool = False,
) -> WirePlan:
    """Deterministically build one HTTP/SSE wire plan and expected ``ReplySpec`` from *seed*."""
    rng = random.Random(seed)

    if dialect is None:
        chosen_dialect = "chat_completions" if force_repeat_tool_id else rng.choice(DIALECTS)
    else:
        chosen_dialect = dialect
    framing = rng.choice(FRAMINGS)

    if force_simple_followup:
        n_words = rng.randint(2, 8)
        text = _make_words(rng, n_words)
        thinking = ""
        n_calls = 0
        finish_reason = "stop"
        cut_last_args = False
    else:
        if force_split_emoji:
            n_words = rng.randint(1, 40)
        elif rng.random() < 0.14:
            n_words = 0
        else:
            n_words = rng.randint(1, 40)
        end_with_think_prefix = n_words > 0 and rng.random() < 0.22
        text = _make_words(
            rng,
            n_words,
            force_emoji=force_split_emoji,
            end_with_think_prefix=end_with_think_prefix,
        )
        has_thinking = rng.random() < 0.55
        thinking = _make_words(rng, rng.randint(1, 18), allow_slash_lt=False) if has_thinking else ""
        n_calls = rng.randint(1 if force_repeat_tool_id else 0, 3)
        if n_calls > 0:
            if not force_repeat_tool_id and rng.random() < 0.22:
                finish_reason = "length"
                cut_last_args = True
            else:
                finish_reason = "tool_calls"
                cut_last_args = False
        else:
            length_prob = 0.35 if n_words == 0 else 0.16
            finish_reason = "length" if rng.random() < length_prob else "stop"
            cut_last_args = False

    ensure_ascii = bool(rng.randint(0, 1))
    tool_calls = _make_tool_calls(
        rng,
        seed,
        chosen_dialect,
        n_calls,
        cut_last_args=cut_last_args,
        ensure_ascii_args=ensure_ascii,
    )

    inp_tokens = rng.randint(10, 4000)
    out_tokens = rng.randint(1, 2000)
    want_split_emoji = force_split_emoji or (rng.random() < 0.45)

    if chosen_dialect == "chat_completions":
        usage_full = {
            "prompt_tokens": inp_tokens,
            "completion_tokens": out_tokens,
            "total_tokens": inp_tokens + out_tokens,
        }
        events, thinking_mode, usage_expected, usage_before_finish, did_split_emoji, repeats_id = (
            _build_chat_completions_events(
                rng,
                text=text,
                thinking=thinking,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                usage_full=usage_full,
                want_split_emoji=want_split_emoji,
                force_repeat_tool_id=force_repeat_tool_id,
            )
        )
    elif chosen_dialect == "anthropic":
        thinking_mode = "anthropic" if thinking else "none"
        events, usage_expected, usage_before_finish, did_split_emoji = _build_anthropic_events(
            rng,
            seed=seed,
            text=text,
            thinking=thinking,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            inp_tokens=inp_tokens,
            out_tokens=out_tokens,
            want_split_emoji=want_split_emoji,
        )
        repeats_id = False
    else:
        thinking_mode = "responses" if thinking else "none"
        events, usage_expected, usage_before_finish, did_split_emoji = _build_responses_events(
            rng,
            seed=seed,
            text=text,
            thinking=thinking,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            inp_tokens=inp_tokens,
            out_tokens=out_tokens,
            want_split_emoji=want_split_emoji,
        )
        repeats_id = False

    nl = rng.choice((b"\n", b"\r\n"))
    data_prefix = rng.choice((b"data: ", b"data:"))

    body_parts: list[bytes] = []
    body_offset = 0
    finish_payload_body_end = 0
    finish_line_body_end = 0
    usage_line_body_end: int | None = None

    for event_name, payload, is_finish in events:
        for extra_line in _random_interstitial_lines(rng, nl):
            body_parts.append(extra_line)
            body_offset += len(extra_line)
        if event_name is not None and rng.random() < 0.7:
            evt_line = f"event: {event_name}".encode("ascii") + nl
            body_parts.append(evt_line)
            body_offset += len(evt_line)
        if isinstance(payload, str):
            payload_bytes = payload.encode("utf-8")
        else:
            payload_bytes = _encode_json_bytes(payload, ensure_ascii=ensure_ascii)
        data_line = data_prefix + payload_bytes + nl
        payload_end = body_offset + len(data_prefix) + len(payload_bytes)
        line_end = body_offset + len(data_line)
        body_parts.append(data_line)
        body_offset = line_end
        if is_finish:
            finish_payload_body_end = payload_end
            finish_line_body_end = line_end
        elif isinstance(payload, dict) and payload.get("choices") == [] and payload.get("usage"):
            usage_line_body_end = line_end
        if rng.random() < 0.6:
            body_parts.append(nl)
            body_offset += len(nl)

    body_bytes = b"".join(body_parts)
    wire_bytes, header_end, spans = _frame_http_response(rng, body_bytes, framing)
    finish_payload_end = _body_offset_to_wire(finish_payload_body_end, header_end, spans)
    finish_line_end = _body_offset_to_wire(finish_line_body_end, header_end, spans)
    usage_line_end = (
        _body_offset_to_wire(usage_line_body_end, header_end, spans)
        if usage_line_body_end is not None
        else None
    )

    cut_byte, cut_in_http_chunk, cut_in_chunk_size_line = _pick_cut_byte(
        rng,
        mode=mode,
        framing=framing,
        wire_len=len(wire_bytes),
        spans=spans,
    )
    send_len = len(wire_bytes) if cut_byte is None else cut_byte
    tcp_writes = _pick_tcp_writes(rng, send_len)

    expects_low_effort_retry = finish_reason == "length" and not tool_calls and not text.strip()
    reply = ReplySpec(
        text=text,
        thinking=thinking,
        thinking_mode=thinking_mode,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        usage=usage_expected,
        usage_before_finish=usage_before_finish,
        has_split_emoji=did_split_emoji,
        repeats_tool_id=repeats_id,
        expects_low_effort_retry=expects_low_effort_retry,
    )

    return WirePlan(
        seed=seed,
        dialect=chosen_dialect,
        framing=framing,
        mode=mode,
        reply=reply,
        wire_bytes=wire_bytes,
        header_end=header_end,
        finish_payload_end=finish_payload_end,
        finish_line_end=finish_line_end,
        usage_line_end=usage_line_end,
        cut_byte=cut_byte,
        cut_in_http_chunk=cut_in_http_chunk,
        cut_in_chunk_size_line=cut_in_chunk_size_line,
        tcp_writes=tcp_writes,
    )


def _read_http_request(conn: socket.socket) -> tuple[str, str, dict[str, str], bytes] | None:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        try:
            chunk = conn.recv(4096)
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    sep = buf.index(b"\r\n\r\n")
    head = bytes(buf[:sep]).decode("latin-1")
    body = bytearray(buf[sep + 4 :])
    lines = head.split("\r\n")
    req_parts = lines[0].split(" ", 2)
    method = req_parts[0] if req_parts else ""
    path = req_parts[1] if len(req_parts) > 1 else ""
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    content_length = int(headers.get("content-length", "0") or "0")
    while len(body) < content_length:
        try:
            chunk = conn.recv(min(65536, content_length - len(body)))
        except OSError:
            break
        if not chunk:
            break
        body.extend(chunk)
    return method, path, headers, bytes(body[:content_length])


@dataclass
class _PlanSlot:
    plan: WirePlan
    silent_event: threading.Event = field(default_factory=threading.Event)
    release_event: threading.Event = field(default_factory=threading.Event)


class StreamSimServer:
    """Real TCP server on 127.0.0.1 serving a scripted sequence of ``WirePlan``s."""

    def __init__(self, plans: Sequence[WirePlan]) -> None:
        self._slots: list[_PlanSlot] = [_PlanSlot(p) for p in plans]
        self._next_idx = 0
        self._lock = threading.Lock()
        self._shutdown = threading.Event()
        self._sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._conn_threads: list[threading.Thread] = []
        self._active_conns: set[socket.socket] = set()
        self.requests: list[ReceivedRequest] = []
        self.sent_writes: list[list[bytes]] = []
        self.port: int = 0

    def slot(self, index: int) -> _PlanSlot:
        return self._slots[index]

    def release_all_silent(self) -> None:
        for slot in self._slots:
            slot.release_event.set()

    def __enter__(self) -> StreamSimServer:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(32)
        srv.settimeout(0.2)
        self._sock = srv
        self.port = srv.getsockname()[1]
        self._accept_thread = threading.Thread(target=self._accept_loop, name="stream-sim-accept")
        self._accept_thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self._shutdown.set()
        self.release_all_silent()
        if self._sock is not None:
            # Wake accept() immediately so teardown does not wait for the socket timeout.
            if self.port:
                try:
                    with socket.create_connection(("127.0.0.1", self.port), timeout=0.1):
                        pass
                except OSError:
                    pass
            try:
                self._sock.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._active_conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=5.0)
            assert not self._accept_thread.is_alive(), "stream-sim accept thread did not stop"
        for th in list(self._conn_threads):
            th.join(timeout=5.0)
            assert not th.is_alive(), f"stream-sim thread {th.name} did not stop"

    def _accept_loop(self) -> None:
        assert self._sock is not None
        conn_num = 0
        while not self._shutdown.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(5.0)
            with self._lock:
                self._active_conns.add(conn)
            conn_num += 1
            th = threading.Thread(
                target=self._serve_conn,
                args=(conn,),
                name=f"stream-sim-conn-{conn_num}",
            )
            self._conn_threads.append(th)
            th.start()

    def _pop_slot(self) -> tuple[int, _PlanSlot] | None:
        with self._lock:
            if self._next_idx >= len(self._slots):
                return None
            idx = self._next_idx
            self._next_idx += 1
            return idx, self._slots[idx]

    def _serve_conn(self, conn: socket.socket) -> None:
        try:
            while not self._shutdown.is_set():
                req = _read_http_request(conn)
                if req is None:
                    return
                method, path, headers, body = req
                popped = self._pop_slot()
                if popped is None:
                    return
                idx, slot = popped
                writes: list[bytes] = []
                with self._lock:
                    self.requests.append(ReceivedRequest(method, path, headers, body, idx))
                    self.sent_writes.append(writes)
                plan = slot.plan
                payload = plan.wire_bytes if plan.cut_byte is None else plan.wire_bytes[: plan.cut_byte]

                pos = 0
                try:
                    for sz in plan.tcp_writes:
                        if pos >= len(payload):
                            break
                        piece = payload[pos : pos + sz]
                        conn.sendall(piece)
                        writes.append(piece)
                        pos += sz
                    if pos < len(payload):
                        tail = payload[pos:]
                        conn.sendall(tail)
                        writes.append(tail)
                except OSError:
                    # Client closed early (e.g. Stop).
                    slot.silent_event.set()
                    return

                if plan.mode == "reset":
                    reset_socket(conn)
                    return
                if plan.mode in ("cut", "cut_late"):
                    return
                if plan.mode == "stop":
                    slot.silent_event.set()
                    slot.release_event.wait(timeout=10.0)
                    return
                if plan.framing == "close":
                    return
        finally:
            with self._lock:
                self._active_conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass


def make_client(
    port: int,
    dialect: str,
    *,
    cancel: SendCancellation | None = None,
    request_timeout: float = 10.0,
) -> LlmClient:
    """Create a real ``LlmClient`` wired to ``127.0.0.1:port`` with the requested dialect shim."""
    model = {
        "chat_completions": "test-model",
        "anthropic": "claude-sonnet-4-6",
        "responses": "gpt-6",
    }[dialect]
    config: dict[str, Any] = {
        "endpoint": f"http://127.0.0.1:{port}",
        "api_key": "test-key",
        "model": model,
        "request_timeout": request_timeout,
    }
    client = LlmClient(config, MagicMock(), cancel=cancel, register_with_send=True)
    if dialect == "anthropic":
        shim = AnthropicShim(client)
        client._get_shim = lambda: shim  # type: ignore[method-assign]
        client.provider = lambda: "anthropic"  # type: ignore[method-assign]
    elif dialect == "responses":
        shim_oai = OpenAIShim(client)
        client._get_shim = lambda: shim_oai  # type: ignore[method-assign]
        client.provider = lambda: "openai"  # type: ignore[method-assign]
    return client


@contextmanager
def fast_client_timings() -> Iterator[None]:
    """Set retry backoff and request pacing to zero so stream fuzz runs complete in seconds."""
    reset_host_pacing_for_tests()
    reset_local_unverified_hosts_for_tests()
    with (
        patch("plugin.framework.client.http_transport.backoff_delay_sec", lambda *a, **kw: 0.0),
        patch("plugin.framework.client.request_controls.backoff_delay_sec", lambda *a, **kw: 0.0),
        patch("plugin.framework.client.http_transport.RequestPacer", lambda *a, **kw: RequestPacer(0.0)),
    ):
        try:
            yield
        finally:
            reset_host_pacing_for_tests()
            reset_local_unverified_hosts_for_tests()
