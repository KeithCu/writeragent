# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import copy
import logging
import re
from typing import TYPE_CHECKING, Any, Mapping, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

from plugin.framework.deal_shim import DEAL_MAX_SHAPE_DIM, deal
from plugin.framework.errors import NetworkError
from plugin.framework.json_utils import replace_lone_surrogates
from .response_normalizers import text_of

log = logging.getLogger(__name__)

# Echo reasoning on assistant messages for multi-turn tool loops (session only, not SQLite).
# False drops reasoning after the first tool round.
PRESERVE_REASONING_IN_SESSION = True
# Truncate string reasoning fields only; 0 = unlimited. Never truncates reasoning_details.
PRESERVE_REASONING_MAX_CHARS = 32000

# OpenAI-compat stream: thinking lives on choices[0].delta (see docs/framework/streaming-and-threading.md).
_THINKING_STRING_FIELDS = ("reasoning_content", "reasoning", "thought", "thinking")
_THINKING_HINT_KEYS = frozenset(_THINKING_STRING_FIELDS) | {"reasoning_details"}
_REASONING_REPLAY_STRING_KEYS = ("reasoning", "reasoning_content")
# Stripped from message_snapshot during streaming so thinking is not double-collected.
# Snapshot stripping and the debug hint set are the same keys, so they cannot drift.
THINKING_DELTA_KEYS = _THINKING_HINT_KEYS
_DETAIL_TEXT_FIELDS = ("text", "summary", "data")
# meta["source"] values set by accumulate_streaming_thinking / honored by ensure.
_STREAMING_SOURCE_VALUES = frozenset({"reasoning_details", "reasoning_content", "reasoning"})


def new_streaming_thinking_meta() -> dict[str, Any]:
    """Initial meta for ``accumulate_streaming_thinking`` / streaming replay.

    **OpenRouter (implemented):** ``reasoning_details`` replay merges streamed
    fragments per ``(type, index)`` or adjacent fragments with no index so each
    block keeps its own type, text or summary, signature, format and id, and
    ``reasoning.encrypted`` blobs stay separate per index. See
    docs/framework/streaming-and-threading.md §3.4 and OpenRouter
    reasoning-tokens docs.

    **Future provider-specific work (not implemented — extend here or in a small
    replay filter before the next request):**
    - **Gemini / provider switch:** drop or replace stale ``reasoning.encrypted`` when
      the upstream provider changes mid tool-loop (OpenRouter ai-sdk-provider#491).
    - **DeepSeek / Kimi / Ollama:** some paths want ``reasoning_content`` or ``reasoning``
      string replay instead of ``reasoning_details`` — pick wire shape from first delta.
    """
    return {"source": None, "detail_fragments": []}


def _truncate_reasoning_string(value: str) -> str:
    max_len = PRESERVE_REASONING_MAX_CHARS
    if max_len <= 0 or len(value) <= max_len:
        return value
    return value[:max_len]


@deal.pre(
    # Streaming can exceed DEAL_MAX_SHAPE_DIM (grid side); chunk count is not a shape dim.
    lambda text_parts, meta, delta: isinstance(text_parts, list) and type(meta) is dict and (meta.get("source") is None or meta.get("source") in _STREAMING_SOURCE_VALUES)
)
@deal.ensure(lambda text_parts, meta, delta, result: meta.get("source") is None or meta.get("source") in _STREAMING_SOURCE_VALUES)
def accumulate_streaming_thinking(text_parts: list[str], meta: dict[str, Any], delta: Mapping[str, Any]) -> None:
    """Append thinking text as each SSE delta arrives; meta records the replay source and keeps every
    ``reasoning_details`` fragment for the per-block merge (first non-empty delta picks the source,
    and a later ``reasoning.encrypted`` fragment forces ``reasoning_details`` so that blob is echoed)."""
    # delta string fields are product-sized (up to PRESERVE_REASONING_MAX_CHARS);
    # cannot shrink without a new DEAL_MAX split. Pytest still runs @deal.
    # crosshair: off
    # Plain dict only — CrossHair AttrDict is isinstance(dict) but field access can crash.
    if type(meta) is not dict:
        return
    if type(delta) is not dict:
        return
    # Shim path (deal absent): clear garbage source so ensure-equivalent invariant holds.
    src = meta.get("source")
    if src is not None and src not in _STREAMING_SOURCE_VALUES:
        meta["source"] = None
    if meta.get("source") is None:
        if isinstance(delta.get("reasoning_details"), list) and delta["reasoning_details"]:
            meta["source"] = "reasoning_details"
        elif isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
            meta["source"] = "reasoning_content"
        elif any(isinstance(delta.get(f), str) and delta[f] for f in ("reasoning", "thought", "thinking")):
            meta["source"] = "reasoning"
    chunk = _thinking_text_from_delta(delta)
    if chunk:
        text_parts.append(chunk)
    details = delta.get("reasoning_details")
    if type(details) is not list:
        return
    for item in details:
        # Plain dict only — CrossHair AttrDict deepcopy can KeyError.
        if type(item) is not dict:
            continue
        # OpenRouter: opaque blobs must be echoed back inside reasoning_details (not readable text).
        if item.get("type") == "reasoning.encrypted":
            meta["source"] = "reasoning_details"
        meta.setdefault("detail_fragments", []).append(copy.deepcopy(item))


def _detail_index(entry: Mapping[str, Any]) -> int | None:
    """Return an entry's integer block index, or None if missing, null, or non-int."""
    idx = entry.get("index")
    return idx if isinstance(idx, int) and not isinstance(idx, bool) else None


def _can_merge_unindexed(prev: dict[str, Any], item: dict[str, Any]) -> bool:
    """Return True when an unindexed fragment continues the immediately preceding unindexed block."""
    if prev.get("index") is not None:
        return False
    item_type = item.get("type")
    if item_type == "reasoning.encrypted" or prev.get("type") != item_type:
        return False
    # A cryptographic signature closes its thinking block; later unindexed fragments start a new block.
    if prev.get("signature"):
        return False
    prev_id = prev.get("id")
    item_id = item.get("id")
    return prev_id is None or item_id is None or prev_id == item_id


def _merge_detail_fragment(dest: dict[str, Any], item: dict[str, Any]) -> None:
    for field in _DETAIL_TEXT_FIELDS:
        piece = item.get(field)
        if isinstance(piece, str) and piece:
            dest[field] = (dest.get(field) or "") + piece
    if item.get("signature") is not None:
        dest["signature"] = item.get("signature")
    for field in ("format", "id"):
        if field in item and dest.get(field) is None:
            dest[field] = item.get(field)


@deal.pre(lambda entries, join_unindexed=False: isinstance(entries, list))
@deal.post(lambda result: isinstance(result, list))
@deal.ensure(lambda entries, result, join_unindexed=False: len(result) <= sum(1 for e in entries if type(e) is dict))
def _merge_reasoning_details(entries: list[Any], *, join_unindexed: bool = False) -> list[Any]:
    """Merge ``reasoning_details`` fragments (same type + index, and optionally adjacent unindexed) into one entry per block."""
    # deepcopy of dict fragments with unbounded string fields.
    # crosshair: off
    if not entries:
        return []
    indexed: dict[tuple[Any, int], dict[str, Any]] = {}
    result: list[dict[str, Any]] = []
    for item in entries:
        # Plain dict only — CrossHair AttrDict is isinstance(dict) but deepcopy can KeyError.
        if type(item) is not dict:
            continue
        idx = _detail_index(item)
        if idx is not None:
            key = (item.get("type"), idx)
            if key in indexed:
                _merge_detail_fragment(indexed[key], item)
                continue
            copied = copy.deepcopy(item)
            indexed[key] = copied
            result.append(copied)
            continue
        # Only stream entries are per-chunk fragments; sync replies and second-pass replays
        # already carry whole blocks, so unindexed entries stay separate unless join_unindexed is set.
        if join_unindexed and item.get("index") is None and result and _can_merge_unindexed(result[-1], item):
            _merge_detail_fragment(result[-1], item)
            continue
        # An unrecognized non-int index (e.g. a string) is still an explicit block label, so keep it as sent.
        result.append(copy.deepcopy(item))
    return result


@deal.post(lambda result: isinstance(result, dict) and set(result.keys()) <= {"reasoning", "reasoning_content", "reasoning_details"})
def _streaming_replay(text: str, meta: Mapping[str, Any]) -> dict[str, Any]:
    # Truncate only raw string reasoning fields, leaving signed reasoning_details blocks intact.
    # crosshair: off
    source = meta.get("source")

    # Each streamed block is replayed whole. OpenRouter forbids rearranging or modifying
    # the reasoning sequence, and Anthropic checks each signature against its own block's text.
    if source == "reasoning_details":
        # Stream entries arrive as per-chunk fragments, so adjacent unindexed fragments join here.
        merged = _merge_reasoning_details(meta.get("detail_fragments") or [], join_unindexed=True)
        readable = [d for d in merged if d.get("type") != "reasoning.encrypted"]
        if not any(d.get("text") or d.get("summary") for d in readable):
            # No fragment carried readable text. The Responses shim streams summaries as
            # `thinking` beside encrypted blobs. The joined text becomes one `reasoning.text`
            # that keeps the first readable fragment's format, signature and index.
            merged = [d for d in merged if d.get("type") == "reasoning.encrypted"]
            if text:
                merged.insert(0, {**(readable[0] if readable else {"index": 0}), "type": "reasoning.text", "text": text})
        # A readable block that never got text, such as OpenRouter's metadata-only first chunk,
        # is not replayed on its own.
        details = [d for d in merged if d.get("type") == "reasoning.encrypted" or d.get("text") or d.get("summary")]
        if not details:
            return {}
        details.sort(key=lambda d: _detail_index(d) or 0)
        return {"reasoning_details": details}

    if not text:
        return {}
    truncated = _truncate_reasoning_string(text)
    if source == "reasoning_content":
        return {"reasoning_content": truncated}
    return {"reasoning": truncated}


def extract_reasoning_replay_from_response(streaming_text: str | None = None, streaming_meta: Mapping[str, Any] | None = None, sync_message: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build the reasoning fields for the next API request: one ``reasoning_details`` entry per streamed block, or one string. See docs/framework/streaming-and-threading.md §3.4."""
    # crosshair: off
    if not PRESERVE_REASONING_IN_SESSION:
        return {}
    if streaming_text is not None:
        return _streaming_replay(streaming_text, streaming_meta or {})
    if not isinstance(sync_message, dict):
        return {}
    msg = sync_message
    details = msg.get("reasoning_details")
    if isinstance(details, list) and details:
        return {"reasoning_details": _merge_reasoning_details(details)}
    for key in _REASONING_REPLAY_STRING_KEYS:
        val = msg.get(key)
        if isinstance(val, str) and val:
            return {key: _truncate_reasoning_string(val)}
    return {}


def reasoning_replay_from_assistant_response(response: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pick reasoning replay keys already merged onto an assistant API response dict."""
    # crosshair: off
    return extract_reasoning_replay_from_response(sync_message=response)


def iterate_sse(stream: Any) -> Iterator[str]:
    """
    Iterate over SSE (Server-Sent Events) data payloads from a stream of lines (bytes).
    Yields the payload string. Supports standard 'data:' prefix and raw JSON lines.
    """
    for line in stream:
        line_str = line.strip()
        if not line_str or line_str.startswith(b":"):
            continue

        if line_str.startswith(b"data:"):
            # Payload is everything after "data:" (starts at index 5)
            payload = line_str[5:].decode("utf-8", errors="replace").strip()
            yield payload
        elif line_str.startswith(b"{"):
            # Raw JSON line (common in some streaming formats like Google Gemini raw stream)
            yield line_str.decode("utf-8", errors="replace").strip()


@deal.post(lambda result: isinstance(result, dict))
def _normalize_stream_delta(chunk_or_delta: object) -> dict[str, Any]:
    """Return choices[0].delta for a chat completion chunk, else the dict as-is (bare delta)."""
    # crosshair: off
    # Plain dict only — CrossHair AttrDict / Literal TypedDict heap crashes on isinstance paths.
    if type(chunk_or_delta) is not dict:
        return {}
    # type(...) is dict is untyped for ty; cast so .get / return stay dict[str, Any].
    chunk = cast("dict[str, Any]", chunk_or_delta)
    choices = chunk.get("choices")
    if type(choices) is list and choices:
        first = choices[0]
        if type(first) is dict:
            delta = first.get("delta")
            if type(delta) is dict:
                return cast("dict[str, Any]", delta)
    return chunk


@deal.pre(lambda delta: isinstance(delta, dict))
@deal.post(lambda result: isinstance(result, str))
def _thinking_text_from_delta(delta: dict[str, Any]) -> str:
    """Extract thinking from a normalized delta (no choices wrapper)."""
    # Nested reasoning_details + unbounded reasoning strings (32k product).
    # crosshair: off
    # Ollama /v1 often uses "reasoning", not "reasoning_content" (Qwen-Agent #789, ollama#12628).
    for field in _THINKING_STRING_FIELDS:
        thinking = delta.get(field)
        if isinstance(thinking, str) and thinking:
            return thinking

    details = delta.get("reasoning_details")
    if isinstance(details, list):
        parts = []
        for item in details:
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type in ("reasoning.text", "thought", "reasoning"):
                    parts.append(text_of(item.get("text")))
                elif item_type == "reasoning.summary":
                    parts.append(text_of(item.get("summary")))
        if parts:
            return "".join(parts)
    return ""


def extract_thinking_from_delta(chunk_or_delta: object) -> str:
    """Extract reasoning/thinking text from a stream chunk or bare delta for display in UI."""
    delta = _normalize_stream_delta(chunk_or_delta)
    result = _thinking_text_from_delta(delta)
    if not result:
        hints = {k: delta.get(k) for k in _THINKING_HINT_KEYS if k in delta}
        if hints:
            # Enable debug logging (writeragent_debug.log) when a provider sends thinking-shaped
            # fields we do not parse — e.g. metadata-only reasoning_details (OpenRouter first chunk).
            log.debug("stream thinking: no extractable text; delta hints=%s", hints)
    return result


def _normalize_delta_tool_calls_ok(delta: dict[str, Any]) -> bool:
    """Postcondition helper: Mistral/Azure null type/arguments repaired on dict tool_calls."""
    # crosshair: off
    tool_calls = delta.get("tool_calls")
    if type(tool_calls) is not list:
        return True
    for tc in tool_calls:
        if type(tc) is not dict:
            continue
        if tc.get("type") is None:
            return False
        fn = tc.get("function")
        if type(fn) is dict and fn.get("arguments") is None:
            return False
    return True


@deal.pre(lambda delta: type(delta) is not dict or (len(delta) <= DEAL_MAX_SHAPE_DIM and (not isinstance(delta.get("tool_calls"), list) or len(delta["tool_calls"]) <= DEAL_MAX_SHAPE_DIM)))
@deal.ensure(lambda delta, result: type(delta) is not dict or "role" not in delta or delta.get("role") is not None)
@deal.ensure(lambda delta, result: type(delta) is not dict or _normalize_delta_tool_calls_ok(delta))
def normalize_delta(delta: object) -> None:
    """Normalize delta for Mistral/Azure compat before accumulate_delta.
    LiteLLM: litellm/litellm_core_utils/streaming_handler.py (role, type, arguments).
    """
    # Plain dict only. Non-dicts and dict subclasses (OrderedDict, CrossHair AttrDict) no-op.
    if type(delta) is not dict:
        return
    delta = cast("dict[str, Any]", delta)
    # LiteLLM streaming_handler.py: "mistral's api returns role as None"
    if "role" in delta and delta["role"] is None:
        delta["role"] = "assistant"
    # Truthy non-lists (e.g. tool_calls=2) must not be iterated — CrossHair counterexample.
    tool_calls = delta.get("tool_calls")
    if type(tool_calls) is not list:
        return
    for tc in tool_calls:
        if type(tc) is not dict:
            continue
        # LiteLLM streaming_handler.py: "mistral's api returns type: None"
        if tc.get("type") is None:
            tc["type"] = "function"
        fn = tc.get("function")
        # LiteLLM streaming_handler.py: "## AZURE - check if arguments is not None"
        if type(fn) is dict and fn.get("arguments") is None:
            fn["arguments"] = ""


class ThinkTagStreamSplitter:
    """Stateful stream splitter for inline <think>...</think> tags in content stream."""

    in_thinking: bool
    _buf: str
    _seen_open: bool

    def __init__(self) -> None:
        self.in_thinking = False
        self._buf = ""
        self._seen_open = False

    def feed(self, chunk: str) -> list[tuple[bool, str]]:
        """Process incoming text chunk and return list of (is_thinking, text_segment)."""
        # crosshair: off
        if not chunk:
            return []

        text = self._buf + chunk
        self._buf = ""
        results: list[tuple[bool, str]] = []
        open_tag = "<think>"
        close_tag = "</think>"
        open_len = len(open_tag)
        close_len = len(close_tag)

        while text:
            if not self.in_thinking:
                open_idx = text.find(open_tag)
                close_idx = text.find(close_tag)

                if close_idx != -1 and (open_idx == -1 or close_idx < open_idx):
                    if self._seen_open:
                        results.append((False, text[: close_idx + close_len]))
                        text = text[close_idx + close_len :]
                        continue
                    # Close-only tag while not in thinking: prefix is thinking, suffix is content.
                    if close_idx > 0:
                        results.append((True, text[:close_idx]))
                    text = text[close_idx + close_len :]
                    continue

                if open_idx != -1:
                    if open_idx > 0:
                        results.append((False, text[:open_idx]))
                    self._seen_open = True
                    self.in_thinking = True
                    text = text[open_idx + open_len :]
                    continue

                # Check for possible partial prefix at the end of text
                partial_match = False
                max_p = min(max(open_len, close_len) - 1, len(text))
                for p_len in range(max_p, 0, -1):
                    suffix = text[-p_len:]
                    if not self._seen_open and close_tag.startswith(suffix):
                        # Hold the whole text, not just suffix: a close-only </think> makes it thinking.
                        # A bare '<' counts too, since it may be the start of </think>.
                        self._buf = text
                        partial_match = True
                        break
                    elif (self._seen_open and close_tag.startswith(suffix) and suffix != "<") or open_tag.startswith(suffix):
                        if len(text) > p_len:
                            results.append((False, text[:-p_len]))
                        self._buf = suffix
                        partial_match = True
                        break
                if partial_match:
                    break
                results.append((False, text))
                break
            else:
                idx = text.find(close_tag)
                if idx != -1:
                    if idx > 0:
                        results.append((True, text[:idx]))
                    self.in_thinking = False
                    text = text[idx + close_len :]
                    continue
                # Check for possible partial prefix of '</think>' at the end of text
                partial_match = False
                for p_len in range(min(close_len - 1, len(text)), 0, -1):
                    suffix = text[-p_len:]
                    if close_tag.startswith(suffix):
                        if len(text) > p_len:
                            results.append((True, text[:-p_len]))
                        self._buf = suffix
                        partial_match = True
                        break
                if partial_match:
                    break
                results.append((True, text))
                break

        coalesced: list[tuple[bool, str]] = []
        for is_t, s in results:
            if not s:
                continue
            if coalesced and coalesced[-1][0] == is_t:
                coalesced[-1] = (is_t, coalesced[-1][1] + s)
            else:
                coalesced.append((is_t, s))
        return coalesced

    def flush(self) -> list[tuple[bool, str]]:
        """Flush any remaining buffered text."""
        if not self._buf:
            return []
        res = [(self.in_thinking, self._buf)]
        self._buf = ""
        return res


_THINK_TAG_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)
_THINK_UNCLOSED_RE = re.compile(r"<think>(.*)", re.DOTALL)


@deal.post(lambda result: isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str) and (result[1] is None or isinstance(result[1], str)))
@deal.ensure(lambda text, result: _THINK_TAG_BLOCK_RE.search(result[0]) is None)
def strip_think_tags(text: str | None) -> tuple[str, str | None]:
    """Strip <think>...</think> tags from text, returning (clean_content, extracted_thinking)."""
    # DOTALL greedy <think> regex hangs deep check even on short ASCII.
    # crosshair: off
    if not text:
        return "", None
    thoughts: list[str] = []

    def repl(m: re.Match[str]) -> str:
        thoughts.append(m.group(1))
        return ""

    clean = _THINK_TAG_BLOCK_RE.sub(repl, text)

    # Close-only </think> applies only when the original string had no <think>.
    if "<think>" not in text:
        if "</think>" in clean:
            parts = clean.split("</think>")
            thoughts.extend(parts[:-1])
            clean = parts[-1]
    else:
        if "<think>" in clean:
            m = _THINK_UNCLOSED_RE.search(clean)
            assert m is not None
            thoughts.append(m.group(1))
            clean = clean[: m.start()]

    clean = clean.strip()
    thinking = "\n\n".join(t.strip() for t in thoughts if t.strip()) if thoughts else None
    return clean, thinking


def has_surrogate_escape(raw: str | bytes | bytearray) -> bool:
    """True when raw JSON contains a ``\\ud`` / ``\\uD`` escape (the only way ``json.loads`` can yield a surrogate)."""
    if isinstance(raw, (bytes, bytearray)):
        return b"\\ud" in raw or b"\\uD" in raw
    return "\\ud" in raw or "\\uD" in raw


class SurrogateJoiner:
    """Join UTF-16 surrogate halves split across streamed JSON chunks and replace lone halves with U+FFFD.

    PyUNO's ``pyString2ustring`` (``pyuno/source/module/pyuno_util.cxx:67-68``) passes
    ``PyUnicode_AsUTF8AndSize``'s error result unchecked to ``OUString``, which crashes
    LibreOffice on Python 3.13+ if any lone surrogate reaches a UNO call.
    """

    _hold: bool
    _held: dict[tuple[Any, ...], str]

    def __init__(self, *, hold: bool = True) -> None:
        self._hold = hold
        self._held = {}

    @property
    def has_pending(self) -> bool:
        return bool(self._held)

    def _clean_str(self, text: str, path: tuple[Any, ...], *, allow_hold: bool = True) -> str:
        held = self._held.pop(path, "") if allow_hold else ""
        # Join a held high half only to a following low half; keep it held across an
        # empty string (providers send "content":"" beside reasoning/tool-call deltas),
        # and otherwise drop it. A half still held when the response ends is dropped.
        if held and (not text or "\udc00" <= text[0] <= "\udfff"):
            text = held + text
        if not text:
            return text
        # Hold a trailing high half only while streaming, never on dict keys or whole bodies.
        if self._hold and allow_hold and "\ud800" <= text[-1] <= "\udbff":
            self._held[path] = text[-1]
            text = text[:-1]
        return replace_lone_surrogates(text)

    def _walk(self, value: Any, path: tuple[Any, ...]) -> Any:
        if isinstance(value, str):
            return self._clean_str(value, path)
        if type(value) is dict:
            return {
                (self._clean_str(k, path, allow_hold=False) if isinstance(k, str) else k): self._walk(v, (*path, k))
                for k, v in value.items()
            }
        if type(value) is list:
            out: list[Any] = []
            for idx, item in enumerate(value):
                step: Any = idx
                if type(item) is dict:
                    item_index = cast("dict[str, Any]", item).get("index")
                    if type(item_index) is int:
                        step = ("index", item_index)
                out.append(self._walk(item, (*path, step)))
            return out
        return value

    def clean(self, value: dict[str, Any]) -> dict[str, Any]:
        """Walk *value* (strings, dicts, lists), joining split pairs and replacing lone surrogates with U+FFFD."""
        # Responses events name their output item in "output_index" and Anthropic events name their
        # content block in "index", both beside "delta". Starting the path with that number keeps
        # one tool call's held half apart from another's.
        item = tuple(value[key] for key in ("output_index", "index") if type(value.get(key)) is int)
        try:
            return self._walk(value, item)
        except RecursionError as exc:
            raise NetworkError("LLM response was not JSON", code="BAD_RESPONSE") from exc
