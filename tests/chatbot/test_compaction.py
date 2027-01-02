"""Unit tests for plugin.chatbot.compaction (PR1; no soffice, no ChatSession)."""

from __future__ import annotations

import json
import logging
import math
import types

import pytest

from plugin.chatbot import compaction as C
from plugin.chatbot.chat_session import OPEN_TRANSCRIPT, SLASH_LOCAL
from plugin.framework.client import model_fetcher as MF
from plugin.framework.errors import NetworkError
from plugin.framework.send_cancellation import SendCancellation
from tests.harness.strip_bundle import is_release_build


class _CancelWhen:
    """Duck-typed cancel scope for tests with dynamic ``is_cancelled``."""

    def __init__(self, predicate):
        self._predicate = predicate

    def is_cancelled(self):
        return self._predicate()


class DummySession:
    def __init__(self, messages, document_context=""):
        self.messages = messages
        self.compaction = None
        self.document_context = document_context

    def messages_for_request(self):
        from plugin.chatbot.chat_session import ChatSession

        return ChatSession.messages_for_request(self)


class GuardConfig(dict):
    """Fails if compact_session reads chat_max_tokens off the client dict."""

    def __getitem__(self, key):
        if key == "chat_max_tokens":
            raise AssertionError("must not read client.config['chat_max_tokens']")
        return super().__getitem__(key)

    def get(self, key, default=None):
        if key == "chat_max_tokens":
            raise AssertionError("must not read client.config.get('chat_max_tokens')")
        return super().get(key, default)


class DummyClient:
    def __init__(
        self,
        *,
        provider="openrouter",
        endpoint="https://openrouter.ai/api/v1",
        model="openai/gpt-oss-120b",
        content="compacted summary",
        reply=None,
        error=None,
    ):
        self.config = GuardConfig(model=model, endpoint=endpoint)
        self._provider = provider
        self._endpoint_url = endpoint
        self._content = content
        self._reply = reply
        self._error = error
        self.calls = []

    def provider(self):
        return self._provider

    def endpoint(self):
        return self._endpoint_url

    def request_with_tools(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if self._error is not None:
            raise self._error
        if self._reply is not None:
            return dict(self._reply)
        return {"content": self._content}


def _ascii(n):
    """ASCII text that estimate_tokens_rough counts as exactly n tokens."""
    return "x" * (n * 4)


def _ascii_total(tokens, prefix="", suffix=""):
    """ASCII ``prefix+body+suffix`` whose rough token count is exactly ``tokens``."""
    body_len = tokens * 4 - len(prefix) - len(suffix)
    if body_len < 0:
        raise AssertionError("wrapper longer than token budget")
    return prefix + ("x" * body_len) + suffix


def _msg(role, tokens=None, text=None, **extra):
    body = text if text is not None else _ascii(tokens if tokens is not None else 1)
    out = {"role": role, "content": body}
    out.update(extra)
    return out


def _system_doc(tokens=2000):
    # Exact token count so keep_recent_tokens inside compact_session matches the plan tables.
    prefix = "base\n\n[DOCUMENT CONTENT]\n"
    suffix = "\n[END DOCUMENT]"
    return {"role": "system", "content": _ascii_total(tokens, prefix, suffix)}


def _tool(call_id, tokens=None, text=None, name="read_range"):
    return _msg("tool", tokens=tokens, text=text, tool_call_id=call_id, name=name)


def _assistant_tools(*calls):
    tool_calls = []
    for item in calls:
        cid, name, args = item if len(item) == 3 else (item[0], item[1], "{}")
        tool_calls.append({"id": cid, "type": "function", "function": {"name": name, "arguments": args}})
    return {"role": "assistant", "content": "", "tool_calls": tool_calls}


def _summary_for_pair_tokens(target):
    lo, hi = 1, target * 8
    found = "s"
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = "s" * mid
        got = C.estimate_tokens(C.summary_pair(cand))
        if got == target:
            return cand
        if got < target:
            lo = mid + 1
            found = cand
        else:
            hi = mid - 1
    return found


def _history_3x1000(system_tokens=2000):
    return [
        _system_doc(system_tokens),
        _msg("user", 1000),
        _msg("assistant", 1000),
        _msg("user", 1000),
    ]


# --- 1. Threshold math (tiered) ------------------------------------------------


def test_compaction_ratio_tiers():
    assert C.compaction_ratio(4096) == 0.70
    assert C.compaction_ratio(8192) == 0.70
    assert C.compaction_ratio(8193) == 0.75
    assert C.compaction_ratio(131072) == 0.75
    assert C.compaction_ratio(511999) == 0.75
    assert C.compaction_ratio(512000) == 0.50


def test_should_compact_tiered_thresholds():
    assert C.should_compact(5733, 8192) is False
    assert C.should_compact(5734, 8192) is True
    assert int(8192 * 0.70) == 5734
    assert C.should_compact(98303, 131072) is False
    assert C.should_compact(98304, 131072) is True
    assert C.should_compact(255999, 512000) is False
    assert C.should_compact(256000, 512000) is True
    assert C.should_compact(100, None) is False
    assert C.should_compact(100, 0) is False
    assert C.should_compact(100, -1) is False


# --- 2. Fit guarantee ----------------------------------------------------------


def test_gen_reserve_and_keep_recent_pinned():
    assert C.gen_reserve(4096) == 256
    assert C.gen_reserve(8192) == 512
    assert C.keep_recent_tokens(4096, 2000, 0) == 1328
    assert C.keep_recent_tokens(4096, 2000, 0, force=True) == 664
    assert C.keep_recent_tokens(4096, 2000, 800) == 528
    assert C.keep_recent_tokens(4096, 3500, 0) is None
    assert C.keep_recent_tokens(8192, 2000, 0) == 2457
    assert C.keep_recent_tokens(131072, 2000, 0) == 20000


def test_fit_guarantee_ceiling_walk_4k():
    session = DummySession(_history_3x1000())
    client = DummyClient(content=_summary_for_pair_tokens(C._summary_budget(4096)))
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    view = C.messages_for_llm(session)
    after = C.estimate_tokens(view)
    assert after <= 4096 - C.gen_reserve(4096)
    tail = session.messages[session.compaction.first_kept_index :]
    assert C.estimate_tokens(tail) <= 1328
    assert C.estimate_tokens(tail) <= 2000  # floor-walk would keep ~2000


def test_exact_fill_of_window_minus_reserve_is_success():
    window = 4096
    reserve = C.gen_reserve(window)
    budget = C._summary_budget(window)
    keep = C.keep_recent_tokens(window, 2000, 0)
    assert keep == 1328
    summary = _summary_for_pair_tokens(budget)
    assert C.estimate_tokens(C.summary_pair(summary)) == budget
    session = DummySession(
        [
            _system_doc(2000),
            _msg("user", 1000),
            _msg("assistant", 1000),
            _msg("user", keep),
        ]
    )
    client = DummyClient(content=summary)
    result = C.compact_session(session, client, window=window)
    assert result.compacted is True
    assert result.reason == "ok"
    assert result.tokens_after == 2000 + budget + keep  # 3840
    assert result.tokens_after == window - reserve
    assert session.compaction is not None


def test_after_equals_window_is_not_success(monkeypatch):
    session = DummySession(_history_3x1000())
    client = DummyClient()
    real = C.estimate_tokens

    def _et(messages):
        if (
            isinstance(messages, list)
            and messages
            and messages[0].get("role") == "system"
            and any("[CONVERSATION SUMMARY]" in str(m.get("content", "")) for m in messages)
        ):
            return 4096
        return real(messages)

    monkeypatch.setattr(C, "estimate_tokens", _et)
    prev = session.compaction
    result = C.compact_session(session, client, window=4096)
    assert result.reason == "failed"
    assert result.compacted is False
    assert result.tokens_after == 4096
    assert session.compaction is prev


def test_applied_view_over_reserve_reverts(monkeypatch, caplog):
    session = DummySession(_history_3x1000())
    client = DummyClient()
    real = C.estimate_tokens

    def _et(messages):
        if (
            isinstance(messages, list)
            and messages
            and messages[0].get("role") == "system"
            and any("[CONVERSATION SUMMARY]" in str(m.get("content", "")) for m in messages)
        ):
            return 4096 - C.gen_reserve(4096) + 1
        return real(messages)

    monkeypatch.setattr(C, "estimate_tokens", _et)
    caplog.set_level(logging.WARNING, logger="plugin.chatbot.compaction")
    result = C.compact_session(session, client, window=4096)
    assert result.reason == "failed"
    assert session.compaction is None
    assert "over budget" in caplog.text


# --- 3 / 21. Estimator ---------------------------------------------------------


def test_estimate_tokens_rough_ascii_cjk_cyrillic():
    assert C.estimate_tokens_rough("hello") == 2
    assert C.estimate_tokens_rough("你好世界") == 4
    cyr = "привет"
    cyr_tokens = C.estimate_tokens_rough(cyr)
    chars_over_4 = math.ceil(len(cyr) / 4)
    assert cyr_tokens > chars_over_4
    arabic = "مرحبا"
    assert C.estimate_tokens_rough(arabic) > math.ceil(len(arabic) / 4)
    # ASCII fast path: no encode needed; still correct.
    assert C.estimate_tokens_rough("abcd") == 1


# --- 4. Document exclusion -----------------------------------------------------


def test_document_content_never_in_summary_or_replaced_in_view():
    live = {"role": "system", "content": "LIVE PROMPT"}
    session = DummySession(
        [live, _msg("user", 1000), _msg("assistant", 1000), _msg("user", 1000)],
        document_context="secret-doc",
    )
    client = DummyClient()
    C.compact_session(session, client, window=4096)
    assert client.calls
    user_body = client.calls[0]["messages"][1]["content"]
    assert "[DOCUMENT CONTENT]" not in user_body
    assert "secret-doc" not in user_body
    view = C.messages_for_llm(session)
    assert view[0] is live or view[0]["content"] == live["content"]
    assert "LIVE PROMPT" in view[0]["content"]
    assert "secret-doc" not in view[0]["content"]
    req = session.messages_for_request()
    assert "secret-doc" in str(req[-1]["content"])
    assert "[DOCUMENT CONTENT]" not in "\n".join(C._summary_lines(session.messages[1:]))


def test_token_estimates_and_keep_recent_with_snapshot():
    from plugin.chatbot.chat_session import request_tail

    base_sys = {"role": "system", "content": "You are a helpful assistant."}
    session = DummySession([base_sys, _msg("user", 10)], document_context="Short doc")
    view = C.messages_for_llm(session)
    assert C.estimate_message_tokens(view[0]) == C.estimate_message_tokens(base_sys)

    tail = request_tail(session)
    assert "Short doc" in tail
    expected_snap_tokens = C.estimate_message_tokens({"role": "user", "content": tail})
    assert expected_snap_tokens > 0

    assert C.keep_recent_tokens(4096, 2000, 0, snapshot_tokens=500) == 828

    client = DummyClient(content="summary")
    res = C.compact_session(session, client, window=4096, force=False)
    expected_before = C.estimate_tokens(view) + expected_snap_tokens
    assert res.tokens_before == expected_before


def test_compaction_counts_tail_tokens_without_document():
    """Compaction counts tail tokens whether or not there is a document."""
    base_sys = {"role": "system", "content": "You are a helpful assistant."}
    session_no_doc = DummySession([base_sys, _msg("user", 10)], document_context="")
    client = DummyClient(content="summary")
    res = C.compact_session(session_no_doc, client, window=4096, force=False)
    view = C.messages_for_llm(session_no_doc)
    assert res.tokens_before == C.estimate_tokens(view)

def test_large_document_snapshot_triggers_proactive_compaction():
    # Session whose transcript tokens alone are under threshold (4096 * 0.70 = 2867),
    # but a large document snapshot pushes total request tokens over threshold.
    live = {"role": "system", "content": "Base"}
    session = DummySession(
        [
            live,
            _msg("user", 300),
            _msg("assistant", 300),
            _msg("user", 300),
            _msg("assistant", 300),
            _msg("user", 300),
            _msg("assistant", 300),
            _msg("user", 300),
            _msg("assistant", 300),
        ],
        document_context="Short doc",
    )
    client = DummyClient(content="summary")

    res1 = C.compact_session(session, client, window=4096, force=False)
    assert res1.compacted is False
    assert res1.reason == "below_threshold"
    assert session.compaction is None

    # Large document context pushes total tokens over threshold to trigger compaction
    session.document_context = "x" * 2400
    res2 = C.compact_session(session, client, window=4096, force=False)
    assert res2.compacted is True
    assert session.compaction is not None


# --- 5. Tool-pair integrity ----------------------------------------------------


def test_find_cut_snaps_forward_off_tool_and_keeps_pairs():
    messages = [
        _system_doc(50),
        _msg("user", 20),
        _assistant_tools(("t1", "read_range"), ("t2", "write_range")),
        _tool("t1", 40),
        _tool("t2", 40),
        _msg("user", 20),
    ]
    # Land the ceiling walk on a role=tool (keep just the last user + last tool).
    last_user = C.estimate_message_tokens(messages[-1])
    last_tool = C.estimate_message_tokens(messages[-2])
    keep = last_user + last_tool
    cut = C.find_cut_index(messages, keep, start_index=1)
    assert cut is not None
    assert messages[cut]["role"] != "tool"
    # The assistant+both tools are together, so landing on t2 snaps forward past both.
    assert cut == 5

    # Sequential multi-round tool iterations also snap forward off the trailing tool result.
    seq_messages = [
        _system_doc(50),
        _msg("user", 20),
        _assistant_tools(("t1", "tool_1")),
        _tool("t1", 30),
        _assistant_tools(("t2", "tool_2")),
        _tool("t2", 30),
        _msg("assistant", 20),
    ]
    seq_keep = C.estimate_message_tokens(seq_messages[-1]) + C.estimate_message_tokens(seq_messages[-2])
    seq_cut = C.find_cut_index(seq_messages, seq_keep, start_index=1)
    assert seq_cut == 6
    assert seq_messages[seq_cut]["role"] == "assistant"


def test_sanitize_drops_orphan_tool_and_dangling_tool_calls():
    orphan = [_msg("user", 4), _tool("missing", 8)]
    cleaned = C.sanitize_tool_pairs(orphan)
    assert all(m.get("role") != "tool" for m in cleaned)

    dangling = [
        _msg("user", 4),
        {
            "role": "assistant",
            "content": "hello",
            "tool_calls": [{"id": "x", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
        },
        _msg("user", 4),
    ]
    cleaned = C.sanitize_tool_pairs(dangling)
    asst = [m for m in cleaned if m.get("role") == "assistant"][0]
    assert "tool_calls" not in asst or not asst.get("tool_calls")
    assert asst["content"] == "hello"


def test_sanitize_drops_null_or_blank_tool_call_id_even_with_a_name():
    """A named call whose id is None or "" stayed paired when a tool row reused that id."""

    def _pair(call_id):
        return [
            _msg("user", 4),
            {
                "role": "assistant",
                "content": "kept text",
                "tool_calls": [
                    {
                        "id": "good",
                        "type": "function",
                        "function": {"name": "read_range", "arguments": "{}"},
                    },
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "read_range", "arguments": "{}"},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "good", "content": "ok"},
            {"role": "tool", "tool_call_id": call_id, "content": "phantom"},
        ]

    for call_id in (None, ""):
        cleaned = C.sanitize_tool_pairs(_pair(call_id))
        asst = [m for m in cleaned if m.get("role") == "assistant"][0]
        assert [tc.get("id") for tc in asst["tool_calls"]] == ["good"]
        tools = [m for m in cleaned if m.get("role") == "tool"]
        assert [m.get("tool_call_id") for m in tools] == ["good"]


def test_sanitize_drops_empty_name_tool_call_and_matching_result():
    """Stream-split phantom (empty name/id) must not stay paired into the next round."""
    messages = [
        _msg("user", 4),
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "good",
                    "type": "function",
                    "function": {"name": "read_range", "arguments": '{"range":"A1"}'},
                },
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": '"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "good", "content": "ok"},
        {"role": "tool", "tool_call_id": "", "content": "UNKNOWN_TOOL"},
    ]
    cleaned = C.sanitize_tool_pairs(messages)
    asst = [m for m in cleaned if m.get("role") == "assistant"][0]
    assert len(asst["tool_calls"]) == 1
    assert asst["tool_calls"][0]["id"] == "good"
    assert asst["tool_calls"][0]["function"]["name"] == "read_range"
    tools = [m for m in cleaned if m.get("role") == "tool"]
    assert len(tools) == 1
    assert tools[0]["tool_call_id"] == "good"


def test_sanitize_tool_pairs_skips_open_transcript():
    """Streaming _open_transcript rows must not break tool_calls and tool result pairing."""
    messages = [
        {"role": "user", "content": "search"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_abc",
                    "type": "function",
                    "function": {"name": "web_research", "arguments": "{}"},
                }
            ],
        },
        {"role": "assistant", "content": "Searching...", "_open_transcript": True},
        {"role": "tool", "tool_call_id": "call_abc", "content": "found results"},
        {"role": "assistant", "content": "Done searching", "_open_transcript": True},
    ]
    cleaned = C.sanitize_tool_pairs(messages)
    assert len(cleaned) == 3
    assert cleaned[0]["role"] == "user"
    assert cleaned[1]["role"] == "assistant"
    assert len(cleaned[1]["tool_calls"]) == 1
    assert cleaned[1]["tool_calls"][0]["id"] == "call_abc"
    assert cleaned[2]["role"] == "tool"
    assert cleaned[2]["tool_call_id"] == "call_abc"
    assert not any(m.get("_open_transcript") for m in cleaned)


def test_tool_rows_after_skips_open_rows_and_dedups():
    """tool_rows_after skips folded open rows and deduplicates multiple tool results per id."""
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_a", "type": "function", "function": {"name": "func_a", "arguments": "{}"}},
                {"id": "call_b", "type": "function", "function": {"name": "func_b", "arguments": "{}"}},
            ],
        },
        {"role": "assistant", "content": "Running a...", "_open_transcript": True},
        {"role": "tool", "tool_call_id": "call_a", "content": "real"},
        {"role": "tool", "tool_call_id": "call_a", "content": "dup"},
        {"role": "assistant", "content": "Running b...", "_open_transcript": True},
        {"role": "tool", "tool_call_id": "call_b", "content": "result_b"},
        {"role": "assistant", "content": "done"},
    ]
    tools, end_idx = C.tool_rows_after(messages, 1)
    assert len(tools) == 2
    assert tools[0] == {"role": "tool", "tool_call_id": "call_a", "content": "real"}
    assert tools[1] == {"role": "tool", "tool_call_id": "call_b", "content": "result_b"}
    assert end_idx == 6
    assert messages[end_idx] == {"role": "assistant", "content": "done"}


def test_sanitize_tool_pairs_keeps_one_result_per_tool_id():
    """sanitize_tool_pairs keeps the first result per id within a block; reused ids across turns stay."""
    messages = [
        {"role": "user", "content": "first"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "real"},
        {"role": "tool", "tool_call_id": "call_0", "content": "filler"},
        {"role": "user", "content": "second"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "turn2_result"},
    ]
    cleaned = C.sanitize_tool_pairs(messages)
    tool_rows = [m for m in cleaned if m.get("role") == "tool"]
    assert len(tool_rows) == 2
    assert tool_rows[0] == {"role": "tool", "tool_call_id": "call_0", "content": "real"}
    assert tool_rows[1] == {"role": "tool", "tool_call_id": "call_0", "content": "turn2_result"}


def test_last_user_snap_does_not_backward_align_into_tool_group():
    messages = [
        _system_doc(10),
        _msg("user", 10),
        _assistant_tools(("t1", "read_range")),
        _tool("t1", 10),
        _msg("user", 10),
    ]
    cut = 4  # already the last user
    assert C.ensure_last_user_in_tail(messages, cut, 1, 10_000) == 4


# --- 6. Image + audio ----------------------------------------------------------


def test_image_and_audio_charged_2000_not_base64_length():
    blob = "A" * 20000
    img = {
        "role": "user",
        "content": [
            {"type": "text", "text": "see"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + blob}},
        ],
    }
    wav_small = {
        "role": "user",
        "content": [{"type": "input_audio", "input_audio": {"data": "U" * 1000, "format": "wav"}}],
    }
    wav_big = {
        "role": "user",
        "content": [{"type": "input_audio", "input_audio": {"data": "U" * 80000, "format": "wav"}}],
    }
    assert C.estimate_message_tokens(img) == C.estimate_tokens_rough("see") + 2000
    assert C.estimate_message_tokens(wav_small) == 2000
    assert C.estimate_message_tokens(wav_big) == 2000
    ser = "\n".join(C._summary_lines([img, wav_big]))
    assert "image data omitted from summary input" in ser
    assert "[audio omitted]" in ser
    assert blob not in ser
    assert "U" * 100 not in ser


# --- 7. Failure leaves history intact ------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("summarizer down"),
        NetworkError("provider error", code="STREAM_ERROR"),
    ],
)
def test_failure_leaves_history_intact(error, caplog):
    messages = _history_3x1000()
    snapshot = [dict(m) for m in messages]
    session = DummySession(messages)
    client = DummyClient(error=error)
    caplog.set_level(logging.ERROR, logger="plugin.chatbot.compaction")
    result = C.compact_session(session, client, window=4096)
    assert result.reason == "failed"
    assert session.compaction is None
    assert session.messages == messages
    assert session.messages == snapshot
    assert "summarizer request raised" in caplog.text


# --- 8. Overflow vs death ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "prompt is too long",
        "request_too_large",
        "is longer than the model's context length",
        "reduce the length of the messages",
        "exceeds the maximum number of tokens allowed",
        "truncating input prompt",
        "maximum prompt length",
        "input is too long for requested model",
        "context window exceeds limit",
        "413 status code (no body)",
        "tokens in request more than max tokens allowed",
        "Prompt exceeds max length",
        "too large for model with 32000 maximum context length",
        "exceeds the limit of",
        "greater than the context length",
        "prompt is too long (see footpm notes)",
        "error: llama.cpp context buffer overflow occurred",
        "llama.cpp internal error: prompt overflow",
    ],
)
def test_is_context_overflow_error_true(text):
    assert C.is_context_overflow_error(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "llama-server process has terminated",
        "0xc0000005",
        "Rate limited (429)",
        "TPM",
        "too many requests",
        "context length exceeded; check your TPM",
        # Hyphen is a word boundary, so foo-tpm-70b matches \btpm\b
        "maximum context length exceeded for model foo-tpm-70b",
    ],
)
def test_is_context_overflow_error_false(text):
    assert C.is_context_overflow_error(text) is False


def test_should_retry_overflow_reasons_and_attempts():
    assert C.should_retry_overflow(0, "ok") is True
    # tokens_before == tokens_after should skip ratio check for below_threshold
    assert C.should_retry_overflow(1, "below_threshold", 1000, 1000) is True
    assert C.should_retry_overflow(2, "ok") is True
    assert C.should_retry_overflow(3, "ok") is False
    for reason in ("nothing_to_compact", "no_window", "failed", "aborted"):
        assert C.should_retry_overflow(0, reason) is False


def test_compact_session_no_window_even_with_force():
    session = DummySession(_history_3x1000())
    client = DummyClient()
    result = C.compact_session(session, client, window=None, force=True)
    assert result.reason == "no_window"
    assert client.calls == []


# --- 9. Nothing to compact -----------------------------------------------------


def test_nothing_to_compact_system_plus_one_user():
    session = DummySession([_system_doc(2000), _msg("user", 100)])
    client = DummyClient()
    result = C.compact_session(session, client, window=4096, force=True)
    assert result.reason == "nothing_to_compact"
    assert C.find_cut_index(session.messages, 1328, start_index=1) is None


# --- 10. View does not mutate --------------------------------------------------


def test_view_does_not_mutate_session_messages():
    tool_body = _ascii(2500)
    messages = [
        _system_doc(2000),
        _msg("user", 1000),
        _msg("assistant", 1000),
        _msg("user", 40),
        _assistant_tools(("t1", "read_range")),
        _tool("t1", text=tool_body),
    ]
    session = DummySession(messages)
    snapshot = [dict(m) for m in messages]
    client = DummyClient()
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    assert len(session.messages) == len(snapshot)
    assert session.messages[-1]["content"] == tool_body
    view = C.messages_for_llm(session)
    dummy = [m for m in view if "[CONVERSATION SUMMARY]" in str(m.get("content"))]
    assert dummy
    assert all("[CONVERSATION SUMMARY]" not in str(m.get("content")) for m in session.messages)
    assert all("Acknowledged. I will continue" not in str(m.get("content")) for m in session.messages)


# --- 12 / 16. Window resolver --------------------------------------------------


def test_ollama_live_num_ctx_no_catalog_fallback(monkeypatch):
    seen = []

    def _query(endpoint, model_id):
        seen.append((endpoint, model_id))
        return 4096

    monkeypatch.setattr(MF, "query_ollama_runtime_num_ctx", _query)
    client = DummyClient(provider="ollama", endpoint="http://localhost:11434", model="llama3")
    assert MF.resolve_context_window(client) == 4096
    assert seen == [("http://localhost:11434", "llama3")]

    monkeypatch.setattr(MF, "query_ollama_runtime_num_ctx", lambda *a, **k: None)
    assert MF.resolve_context_window(client) is None  # not 256k, not catalog


def test_non_ollama_does_not_query_ollama(monkeypatch):
    monkeypatch.setattr(
        MF,
        "query_ollama_runtime_num_ctx",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("/api/show must not run")),
    )
    client = DummyClient(provider="openrouter", model="openai/gpt-oss-120b")
    assert isinstance(MF.resolve_context_window(client), int)


def test_openrouter_nitro_equivalence_not_raw_ids():
    # Catalog stores openai/gpt-oss-120b:nitro; caller has the unsuffixed id.
    unsuffixed = DummyClient(provider="openrouter", model="openai/gpt-oss-120b")
    nitro = DummyClient(provider="openrouter", model="openai/gpt-oss-120b:nitro")
    resolved = MF.resolve_context_window(unsuffixed)
    assert isinstance(resolved, int)
    assert resolved == MF.resolve_context_window(nitro)
    unknown = DummyClient(provider="openrouter", model="totally-unknown/model")
    assert MF.resolve_context_window(unknown) is None


def test_resolve_context_window_slash_lru_unknown_is_none():
    """Slash LRU ids are not in DEFAULT_MODELS — compact returns no_window, no retry."""
    client = DummyClient(
        provider="custom",
        model="mock-bravo",
        endpoint="http://127.0.0.1:18766",
    )
    assert MF.resolve_context_window(client) is None


def _clear_v1_context_cache_keys(substr):
    import plugin.framework.client.model_fetcher as mf

    for key in [k for k in list(mf._catalog_memos) if substr in k]:
        mf._catalog_memos.pop(key, None)


def test_resolve_context_window_prefers_cached_live_over_catalog():
    """Settings/sidebar harvest wins over stale DEFAULT_MODELS (Together MiniMax)."""
    from unittest.mock import patch

    from plugin.framework.client import model_fetcher as mf

    endpoint = "http://127.0.0.1:58921"
    _clear_v1_context_cache_keys("58921")
    payload = [{"id": "MiniMaxAI/MiniMax-M3", "context_length": 524288}]
    try:
        with patch("plugin.framework.client.requests.sync_request", return_value=payload):
            mf.fetch_available_models(endpoint)
        client = DummyClient(
            provider="together",
            endpoint=endpoint,
            model="MiniMaxAI/MiniMax-M3",
        )
        assert MF.resolve_context_window(client) == 524288
    finally:
        _clear_v1_context_cache_keys("58921")


def test_resolve_context_window_openrouter_nitro_uses_cached_base():
    from unittest.mock import patch

    from plugin.framework.client import model_fetcher as mf

    endpoint = "http://127.0.0.1:58922"
    _clear_v1_context_cache_keys("58922")
    payload = {"data": [{"id": "openai/gpt-oss-120b", "context_length": 99999}]}
    try:
        with patch("plugin.framework.client.requests.sync_request", return_value=payload):
            mf.fetch_available_models(endpoint)
        client = DummyClient(
            provider="openrouter",
            endpoint=endpoint,
            model="openai/gpt-oss-120b:nitro",
        )
        assert MF.resolve_context_window(client) == 99999
    finally:
        _clear_v1_context_cache_keys("58922")


def test_resolve_context_window_uses_client_api_key():
    from unittest.mock import patch

    from plugin.framework.client import model_fetcher as mf

    endpoint_pasted = "http://chat.openwebui.example/api"
    endpoint_stripped = "http://chat.openwebui.example"
    payload = {"data": [{"id": "m-owu", "context_length": 8192}]}
    try:
        with patch("plugin.framework.client.requests.sync_request", return_value=payload):
            mf.fetch_available_models(endpoint_pasted, api_key_override="sk-owu")
        client = DummyClient(
            provider="custom",
            endpoint=endpoint_stripped,
            model="m-owu",
        )
        client.config["api_key"] = "sk-owu"
        assert MF.resolve_context_window(client) == 8192
    finally:
        _clear_v1_context_cache_keys("openwebui.example")


def test_ollama_ignores_v1_context_cache(monkeypatch):
    from unittest.mock import patch

    from plugin.framework.client import model_fetcher as mf

    endpoint = "http://127.0.0.1:58924"
    _clear_v1_context_cache_keys("58924")
    payload = {"data": [{"id": "llama3", "context_length": 32768}]}
    try:
        with patch("plugin.framework.client.requests.sync_request", return_value=payload):
            mf.fetch_available_models(endpoint)
        monkeypatch.setattr(MF, "query_ollama_runtime_num_ctx", lambda *a, **k: None)
        client = DummyClient(provider="ollama", endpoint=endpoint, model="llama3")
        assert MF.resolve_context_window(client) is None
    finally:
        _clear_v1_context_cache_keys("58924")


def test_resolve_context_window_does_not_fetch_v1_models():
    from unittest.mock import patch

    client = DummyClient(
        provider="groq",
        endpoint="http://127.0.0.1:58925",
        model="not-in-catalog/model",
    )
    with patch("plugin.framework.client.requests.sync_request") as mock_sync:
        assert MF.resolve_context_window(client) is None
        mock_sync.assert_not_called()


def test_resolve_context_window_anthropic_without_live_list():
    _clear_v1_context_cache_keys("api.anthropic.com")
    client = DummyClient(
        provider="anthropic",
        endpoint="https://api.anthropic.com",
        model="claude-sonnet-5-6",
    )
    window = MF.resolve_context_window(client)
    assert isinstance(window, int) and window > 0


def test_compact_session_max_tokens_never_reads_chat_max_tokens():
    session = DummySession(_history_3x1000())
    client = DummyClient()
    result = C.compact_session(session, client, window=4096, max_tokens=512)
    assert result.reason == "ok"
    assert len(client.calls) == 1
    assert client.calls[0]["max_tokens"] == 512
    assert client.calls[0]["stream"] is False
    assert client.calls[0]["tools"] is None
    assert client.calls[0]["prepend_dev_build_system_prefix"] is False


# --- 13. UPDATE path -----------------------------------------------------------


def test_update_path_slices_only_new_unsummarized_turns():
    session = DummySession(_history_3x1000())
    client = DummyClient(content="first-summary")
    r1 = C.compact_session(session, client, window=4096)
    assert r1.compacted is True
    k = session.compaction.first_kept_index
    first_body = client.calls[0]["messages"][1]["content"]
    assert "<previous-summary>" not in first_body
    session.messages.append(_msg("user", 900))
    session.messages.append(_msg("assistant", 900))
    session.messages.append(_msg("user", 400))
    client._content = "second-summary"
    r2 = C.compact_session(session, client, window=4096, force=True)
    assert r2.compacted is True
    assert session.compaction.first_kept_index > k
    update_body = client.calls[1]["messages"][1]["content"]
    assert "<previous-summary>" in update_body
    assert "first-summary" in update_body
    assert "[DOCUMENT CONTENT]" not in update_body


# --- 15. find_cut_index ceiling ------------------------------------------------


def test_find_cut_index_ceiling_and_oversized_last_user():
    messages = [
        _system_doc(10),
        _msg("user", 1000),
        _msg("assistant", 1000),
        _msg("user", 1000),
    ]
    cut = C.find_cut_index(messages, 1328, start_index=1)
    assert cut is not None
    assert C.estimate_tokens(messages[cut:]) <= 1328
    assert C.estimate_tokens(messages[cut:]) != 2000
    huge = [_system_doc(10), _msg("user", 2000)]
    assert C.find_cut_index(huge, 1328, start_index=1) is None


# --- 17. Last-user snap --------------------------------------------------------


def test_ensure_last_user_in_tail_snap_and_none():
    messages = [
        _system_doc(10),
        _msg("user", 100),
        _assistant_tools(("t1", "read_range")),
        _tool("t1", 200),
    ]
    # Cut at assistant; user+tail still fits.
    assert C.ensure_last_user_in_tail(messages, 2, 1, 500) == 1
    # Same snap would exceed keep.
    assert C.ensure_last_user_in_tail(messages, 2, 1, 250) is None
    # Already in tail.
    assert C.ensure_last_user_in_tail(messages, 1, 1, 500) == 1
    blank = [
        _system_doc(10),
        _msg("user", 40),
        _assistant_tools(("t1", "read_range")),
        _tool("t1", 20),
        _msg("user", text="   "),
    ]
    last = None
    for i in range(len(blank) - 1, 0, -1):
        if C._is_real_user(blank[i]):
            last = i
            break
    assert last == 1


# --- 18. Tool-stub serialize ---------------------------------------------------


def test_serialize_stubs_tool_bodies_over_200_and_formats_tool_calls():
    body_201 = "a" * 201
    body_200 = "b" * 200
    messages = [
        _assistant_tools(("c1", "read_file", '{"path":"/tmp/x"}')),
        _tool("c1", text=body_201),
        _tool("c2", text=body_200),
    ]
    # Name for c2 has no matching assistant; generic "tool".
    text = "\n".join(C._summary_lines(messages))
    assert "[read_file] (201 chars)" in text
    assert body_201 not in text
    assert body_200 in text
    assert "ASSISTANT: read_file(" in text
    assert messages[1]["content"] == body_201  # session/input unchanged

    empty_asst = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "z", "type": "function", "function": {"name": "read_file", "arguments": "x" * 5000}}
        ],
    }
    ser = "\n".join(C._summary_lines([empty_asst]))
    assert ser.startswith("ASSISTANT: ")
    assert ser != "ASSISTANT: "
    assert "read_file(" in ser
    assert "…" in ser
    assert len(ser) < 5000 + 50


# --- 19. Temporal anchoring ----------------------------------------------------


def test_temporal_anchoring_present(monkeypatch):
    session = DummySession(_history_3x1000())
    client = DummyClient()

    class _Date:
        @staticmethod
        def today():
            return types.SimpleNamespace(isoformat=lambda: "2026-09-10")

    monkeypatch.setattr(C.datetime, "date", _Date)
    C.compact_session(session, client, window=4096)
    body = client.calls[0]["messages"][1]["content"]
    assert "2026-09-10" in body


# --- 22. 5% shrink gate --------------------------------------------------------


def test_five_percent_shrink_gate():
    # Hermes turn_overflow.compress_scored_by_tokens :203 is new_tokens < original * 0.95.
    # Exact 5% is not a shrink.
    assert C.should_retry_overflow(0, "ok", 1000, 950) is False
    assert C.should_retry_overflow(0, "ok", 1000, 949) is True
    assert C.should_retry_overflow(0, "ok", 1000, 960) is False
    assert C.should_retry_overflow(0, "ok", 1000, 951) is False


# --- 23. Tail-pressure stub (4k fat newest tool) --------------------------------


def test_tail_pressure_stub_fat_newest_tool():
    tool_body = _ascii(2500)
    last_user = _msg("user", 40)
    messages = [
        _system_doc(2000),
        _msg("user", 1000),
        _msg("assistant", 1000),
        last_user,
        _assistant_tools(("t1", "read_range")),
        _tool("t1", text=tool_body),
    ]
    session = DummySession(messages)
    client = DummyClient()
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    assert result.reason == "ok"
    assert result.tokens_after <= 4096 - C.gen_reserve(4096)
    assert session.messages[-1]["content"] == tool_body
    view = C.messages_for_llm(session)
    assert C.estimate_tokens(view) <= 3840
    # Last user stays in the tail; the fat tool is stubbed only in the view.
    tail = view[3:]  # after system + summary pair
    assert any(m.get("content") == last_user["content"] for m in tail)
    stubbed = [m for m in view if m.get("role") == "tool"]
    assert stubbed
    assert stubbed[0]["content"] != tool_body
    assert "chars)" in stubbed[0]["content"]
    assert session.compaction.stubbed_tool_call_ids


# --- 25. Last-user snap then tail-pressure (#10896) ----------------------------


def test_last_user_snap_then_tail_pressure():
    # group < keep 1328 so find_cut_index succeeds; user+group > keep so snap
    # would be None without stub. ~400 user + ~1000 tool.
    last_user = _msg("user", 400)
    tool_body = _ascii(1000)
    messages = [
        _system_doc(2000),
        _msg("user", 1000),
        _msg("assistant", 1000),
        last_user,
        _assistant_tools(("t1", "read_range")),
        _tool("t1", text=tool_body),
    ]
    keep = C.keep_recent_tokens(4096, 2000, 0)
    assert keep == 1328
    group = messages[-2:]
    assert C.estimate_tokens(group) < keep
    assert C.estimate_tokens([last_user] + group) > keep
    session = DummySession(messages)
    client = DummyClient()
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True, result
    assert result.tokens_after <= 3840
    assert session.messages[-1]["content"] == tool_body
    view = C.messages_for_llm(session)
    assert any(m.get("content") == last_user["content"] for m in view)
    view_tools = [m for m in view if m.get("role") == "tool"]
    assert view_tools and view_tools[0]["content"] != tool_body


# --- extras: status / abort / below_threshold ----------------------------------


def test_status_callback_only_when_summarizer_runs():
    statuses = []
    small = DummySession([_system_doc(100), _msg("user", 10)])
    client = DummyClient()
    C.compact_session(
        small, client, window=4096, status_callback=statuses.append
    )
    assert statuses == []

    session = DummySession(_history_3x1000())
    C.compact_session(
        session, client, window=4096, status_callback=statuses.append
    )
    assert statuses[0] == "Compacting conversation..."
    assert statuses[-1] == "Thinking..."


def test_status_callback_translates_statuses(monkeypatch):
    monkeypatch.setattr("plugin.chatbot.compaction._", lambda s: f"T:{s}")
    statuses = []
    session = DummySession(_history_3x1000())
    client = DummyClient()
    C.compact_session(
        session, client, window=4096, status_callback=statuses.append
    )
    assert statuses[0] == "T:Compacting conversation..."
    assert statuses[-1] == "T:Thinking..."


def test_stop_checker_aborts_without_mutating():
    session = DummySession(_history_3x1000())
    client = DummyClient()
    scope = SendCancellation()
    scope.cancel()
    result = C.compact_session(
        session, client, window=4096, cancel=scope
    )
    assert result.reason == "aborted"
    assert session.compaction is None
    assert client.calls == []


def test_below_threshold_skips_http():
    session = DummySession([_system_doc(100), _msg("user", 20), _msg("assistant", 20)])
    client = DummyClient()
    result = C.compact_session(session, client, window=4096)
    assert result.reason == "below_threshold"
    assert client.calls == []


def test_tool_schema_tokens_in_numerator():
    tools = [{"type": "function", "function": {"name": "x", "parameters": {"type": "object"}}}]
    session = DummySession([_system_doc(100), _msg("user", 20)])
    client = DummyClient()
    result = C.compact_session(session, client, window=4096, tools=tools)
    assert result.reason == "below_threshold"
    assert result.tokens_before == C.estimate_tokens(C.messages_for_llm(session)) + C.tool_schema_tokens(tools)
    assert C.tool_schema_tokens(None) == 0
    assert C.tool_schema_tokens([]) == 0


# --- Coverage hardening & edge case tests --------------------------------------


def test_empty_or_whitespace_summary_fails(caplog):
    caplog.set_level(logging.WARNING, logger="plugin.chatbot.compaction")

    session1 = DummySession(_history_3x1000())
    client1 = DummyClient(content="")
    result1 = C.compact_session(session1, client1, window=4096)
    assert result1.reason == "failed"
    assert result1.compacted is False
    assert session1.compaction is None

    session2 = DummySession(_history_3x1000())
    client2 = DummyClient(content="   \n\t  ")
    result2 = C.compact_session(session2, client2, window=4096)
    assert result2.reason == "failed"
    assert result2.compacted is False
    assert session2.compaction is None

    caplog.clear()
    session3 = DummySession(_history_3x1000())
    client3 = DummyClient(reply={"content": "", "reasoning": "…", "finish_reason": "length"})
    result3 = C.compact_session(session3, client3, window=4096)
    assert result3.reason == "failed"
    assert result3.compacted is False
    assert session3.compaction is None
    assert len(client3.calls) == 2
    assert "summarizer reply empty (attempts=2" in caplog.text

    caplog.clear()
    session4 = DummySession(_history_3x1000())
    client4 = DummyClient(
        reply={
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "x", "arguments": "{}"}}],
            "finish_reason": "tool_calls",
        }
    )
    result4 = C.compact_session(session4, client4, window=4096)
    assert result4.reason == "failed"
    assert result4.compacted is False
    assert session4.compaction is None
    assert len(client4.calls) == 2
    assert "summarizer reply empty (attempts=2" in caplog.text
    assert "tool_calls=True" in caplog.text


def test_summary_truncation_while_loop_and_cap_summary():
    assert C._cap_running_summary("short", 4096) == "short"
    budget = C._summary_budget(4096)
    final = C._cap_running_summary("a" * (budget * C.CHARS_PER_TOKEN + 50), 4096)
    assert len(final) <= max(32, budget * C.CHARS_PER_TOKEN * 3 // 4)
    assert final.endswith(C._SUMMARY_TRUNCATION_MARKER)

    # Client returns an oversized summary (~2000 tokens) exceeding _summary_budget(4096)=512
    session = DummySession(_history_3x1000())
    client = DummyClient(content="Summary paragraph.\n" + ("detail info " * 600))
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    assert result.reason == "ok"
    assert session.compaction is not None
    assert C._SUMMARY_TRUNCATION_MARKER in session.compaction.summary
    assert C.estimate_tokens(C.summary_pair(session.compaction.summary)) <= C._summary_budget(4096)


def test_compact_aborts_when_message_list_is_replaced(caplog):
    """Clear swaps the list while the summarizer is in flight."""
    session = DummySession(_history_3x1000())
    client = DummyClient(content="valid summary")

    def _swap(messages, **kwargs):
        session.messages = list(session.messages)
        return {"content": "valid summary"}

    client.request_with_tools = _swap
    caplog.set_level(logging.INFO, logger="plugin.chatbot.compaction")
    result = C.compact_session(session, client, window=4096)
    assert result.reason == "aborted"
    assert result.compacted is False
    assert session.compaction is None
    if not is_release_build():  # log.info call site is stripped in release bundles
        assert "session messages replaced" in caplog.text


def test_stop_checker_after_http_returns_aborts(caplog):
    session = DummySession(_history_3x1000())
    client = DummyClient(content="valid summary")
    calls = {"n": 0}

    def _checker():
        calls["n"] += 1
        # False on first call (preflight check), True on second call (after client.request_with_tools)
        return calls["n"] > 1

    caplog.set_level(logging.INFO, logger="plugin.chatbot.compaction")
    result = C.compact_session(session, client, window=4096, cancel=_CancelWhen(_checker))
    assert result.reason == "aborted"
    assert result.compacted is False
    assert session.compaction is None
    assert len(client.calls) == 1
    if not is_release_build():  # log.info call site is stripped in release bundles
        assert "stop requested after summarizer reply" in caplog.text


def test_flatten_content_and_tool_name_fallbacks():
    assert C.flatten_content(None) == ("", 0, 0)
    assert C.flatten_content(12345) == ("", 0, 0)
    mixed_content = [
        {"type": "text", "text": "hello"},
        "stray_string",
        None,
        {"type": "unknown_type"},
        {"type": "text", "text": "world"},
    ]
    text, n_img, n_aud = C.flatten_content(mixed_content)
    assert text == "hello\nstray_string\nworld"
    assert n_img == 0
    assert n_aud == 0

    # _tool_name_for fallback when no matching tool_call_id
    msgs = [_msg("user", 10), _tool("unmatched_id", 20)]
    assert C._tool_name_for(msgs, 1) == "tool"

    # _tool_name_for fallback when preceding assistant has no tool_calls
    msgs_no_tcs = [{"role": "assistant", "content": "no tools"}, _tool("t1", 20)]
    assert C._tool_name_for(msgs_no_tcs, 1) == "tool"


def test_newest_assistant_tool_span_empty_tool_calls_and_no_assistant():
    msgs_no_tcs = [_system_doc(10), _msg("user", 10), {"role": "assistant", "content": "plain text"}]
    assert C.newest_assistant_tool_span(msgs_no_tcs, 1) is None

    msgs_no_asst = [_system_doc(10), _msg("user", 10)]
    assert C.newest_assistant_tool_span(msgs_no_asst, 1) is None


def test_messages_for_llm_empty_returns_empty():
    assert C.messages_for_llm(DummySession([])) == []


def test_resolve_context_window_provider_exceptions():
    class ExceptionClient:
        config = {"model": "openai/gpt-oss-120b"}

        def provider(self):
            raise RuntimeError("provider unavailable")

    # Should not crash on provider exception; falls back to catalog matching
    assert isinstance(MF.resolve_context_window(ExceptionClient()), int)

    class BadEndpointClient:
        config = {"model": "llama3"}

        def provider(self):
            return "ollama"

        def endpoint(self):
            raise RuntimeError("endpoint failed")

    assert MF.resolve_context_window(BadEndpointClient()) is None


def test_estimate_message_tokens_counts_reasoning_replay():
    reasoning = "r" * 4000
    reasoning_content = "c" * 8000
    details = [{"type": "reasoning.encrypted", "data": "d" * 12000, "index": 0}]
    blob = json.dumps(details, ensure_ascii=False, separators=(",", ":"))

    assert C.estimate_message_tokens({"role": "assistant", "content": "", "reasoning": reasoning}) == C.estimate_tokens_rough(reasoning)
    assert C.estimate_message_tokens({"role": "assistant", "content": "", "reasoning_content": reasoning_content}) == C.estimate_tokens_rough(reasoning_content)
    assert C.estimate_message_tokens({"role": "assistant", "content": "", "reasoning_details": details}) == C.estimate_tokens_rough(blob)

    combined = {
        "role": "assistant",
        "content": "done",
        "reasoning": reasoning,
        "reasoning_content": reasoning_content,
        "reasoning_details": details,
    }
    expected = (
        C.estimate_tokens_rough("done")
        + C.estimate_tokens_rough(reasoning)
        + C.estimate_tokens_rough(reasoning_content)
        + C.estimate_tokens_rough(blob)
    )
    assert C.estimate_message_tokens(combined) == expected
    assert C.estimate_message_tokens({"role": "assistant", "content": "", "reasoning": "", "reasoning_content": None, "reasoning_details": []}) == 1


def _reasoning_history(pairs, old_text, old_reasoning, rounds, round_reasoning, tool_chars=400, user_chars=200):
    messages = [{"role": "system", "content": "s" * 4000}]
    for _idx in range(pairs):
        messages.append({"role": "user", "content": "q" * user_chars})
        messages.append({"role": "assistant", "content": "a" * old_text, "reasoning_content": "r" * old_reasoning})
    messages.append({"role": "user", "content": "Rewrite section 3."})
    for round_idx in range(rounds):
        cid = f"c{round_idx}"
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": cid, "function": {"name": "get_content", "arguments": "{}"}}],
            "reasoning_content": "r" * round_reasoning,
        })
        messages.append({"role": "tool", "tool_call_id": cid, "content": "t" * tool_chars})
    return messages


@pytest.mark.parametrize("force", [False, True])
def test_compact_session_current_turn_reasoning_still_compacts_older_turns(force):
    messages = _reasoning_history(20, 4000, 0, 3, 14000)
    session = DummySession(messages)
    result = C.compact_session(session, DummyClient(), window=32_768, force=force)
    assert result.reason == "ok"
    assert any(m.get("role") == "user" and m.get("content") == "Rewrite section 3." for m in C.messages_for_llm(session))


def test_compact_session_old_turn_reasoning_still_counts_toward_cut():
    messages = _reasoning_history(20, 400, 6000, 0, 0)
    session = DummySession(messages)
    result = C.compact_session(session, DummyClient(), window=32_768, force=True)
    assert result.reason == "ok"


def test_compact_session_overfull_reasoning_turn_cuts_at_last_user():
    messages = _reasoning_history(7, 4000, 0, 3, 32000, user_chars=400)
    session = DummySession(messages)
    result = C.compact_session(session, DummyClient(), window=32_768, force=False)
    assert result.reason == "ok"
    assert any(m.get("role") == "user" and m.get("content") == "Rewrite section 3." for m in C.messages_for_llm(session))


def test_compact_session_small_chat_with_reasoning_not_compacted():
    messages = [
        {"role": "system", "content": "s" * 4000},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "LAST"},
        {"role": "assistant", "content": "done", "reasoning_content": "r" * 40},
    ]
    session = DummySession(messages)
    result = C.compact_session(session, DummyClient(), window=131_072, force=True)
    assert result.reason == "nothing_to_compact"


def test_compaction_cut_on_dropped_assistant_keeps_ack():
    dangling = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc1", "function": {"name": "get_content", "arguments": "{}"}}],
    }
    phantom = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "", "function": {"name": "get_content", "arguments": "{}"}}],
    }
    phantom_tool = {"role": "tool", "tool_call_id": "", "content": "ignored"}

    for extra_tail in (
        [dangling, _msg("user", 20)],
        [phantom, phantom_tool, _msg("user", 20)],
    ):
        messages = [_system_doc(50), _msg("user", 20), _msg("assistant", 30), *extra_tail]
        cut = 3
        session = DummySession(messages)
        session.compaction = C.CompactionState(
            summary="Test Summary",
            first_kept_index=cut,
            kept_message_id=id(messages[cut]),
        )
        view = C.messages_for_llm(session)
        assert [m.get("role") for m in view] == ["system", "user", "assistant", "user"]
        assert "Acknowledged. I will continue from the summary above." in view[2]["content"]

    messages_empty_end = [_system_doc(50), _msg("user", 20), _msg("assistant", 30), dangling]
    session_end = DummySession(messages_empty_end)
    session_end.compaction = C.CompactionState(
        summary="Test Summary",
        first_kept_index=3,
        kept_message_id=id(messages_empty_end[3]),
    )
    assert [m.get("role") for m in C.messages_for_llm(session_end)] == ["system", "user", "assistant"]


def test_compaction_cut_on_assistant_with_text_and_dangling_tools_omits_ack():
    messages = [
        _system_doc(50),
        _msg("user", 20),
        _msg("assistant", 30),
        {
            "role": "assistant",
            "content": "Checking now.",
            "tool_calls": [{"id": "tc1", "function": {"name": "get_content", "arguments": "{}"}}],
        },
        _msg("user", 20),
    ]
    session = DummySession(messages)
    session.compaction = C.CompactionState(
        summary="Test Summary",
        first_kept_index=3,
        kept_message_id=id(messages[3]),
    )
    view = C.messages_for_llm(session)
    assert [m.get("role") for m in view] == ["system", "user", "assistant", "user"]
    assert view[2]["content"] == "Checking now."
    assert "tool_calls" not in view[2]


def test_compaction_cut_on_assistant_omits_ack():
    # Transcript where cut lands on an assistant and tail begins with assistant
    messages = [
        _system_doc(50),
        _msg("user", 20),
        _msg("assistant", 30),
        _msg("user", 20),
        _msg("assistant", 30),
        _msg("user", 20),
        _msg("assistant", 30),
    ]
    # Keep budget fits from index 4 (assistant) onwards
    # Index 4 is assistant, index 5 is user, index 6 is assistant
    keep = (
        C.estimate_message_tokens(messages[4])
        + C.estimate_message_tokens(messages[5])
        + C.estimate_message_tokens(messages[6])
    )
    cut = C.find_cut_index(messages, keep, start_index=1)
    assert cut == 4
    cut = C.ensure_last_user_in_tail(messages, cut, 1, keep)
    assert cut == 4  # last user (index 5) is already in tail

    session = DummySession(messages)
    session.compaction = C.CompactionState(
        summary="Test Summary",
        first_kept_index=cut,
        kept_message_id=id(messages[cut]),
    )
    view = C.messages_for_llm(session)

    roles = [m.get("role") for m in view]
    # No two adjacent assistant roles anywhere in view
    for r1, r2 in zip(roles[:-1], roles[1:]):
        assert not (r1 == "assistant" and r2 == "assistant"), f"Adjacent assistants: {roles}"

    # Summary user is present
    summary_rows = [m for m in view if "[CONVERSATION SUMMARY]" in m.get("content", "")]
    assert len(summary_rows) == 1
    assert summary_rows[0]["role"] == "user"

    # Dummy ack string is absent
    ack_rows = [m for m in view if "Acknowledged. I will continue from the summary above." in m.get("content", "")]
    assert len(ack_rows) == 0


def test_compaction_cut_on_user_includes_ack():
    messages = [
        _system_doc(50),
        _msg("user", 20),
        _msg("assistant", 30),
        _msg("user", 20),
        _msg("assistant", 30),
    ]
    cut = 3  # user
    session = DummySession(messages)
    session.compaction = C.CompactionState(
        summary="Test Summary",
        first_kept_index=cut,
        kept_message_id=id(messages[cut]),
    )
    view = C.messages_for_llm(session)

    # Ack string is present
    ack_rows = [m for m in view if "Acknowledged. I will continue from the summary above." in m.get("content", "")]
    assert len(ack_rows) == 1
    assert ack_rows[0]["role"] == "assistant"


def test_stale_first_kept_index_past_len_drops_compaction():
    session = DummySession([_system_doc(10), _msg("user", 10)])
    session.compaction = C.CompactionState(
        summary="OLD CHAT",
        first_kept_index=50,
        kept_message_id=0,
    )
    view = C.messages_for_llm(session)
    assert session.compaction is None
    assert view == session.messages
    assert not any("OLD CHAT" in m.get("content", "") for m in view)


def test_stale_anchor_mismatch_drops_compaction_and_resummarizes():
    messages = [_system_doc(10), _msg("user", 10), _msg("assistant", 10), _msg("user", 10), _msg("assistant", 10)]
    cut = 3
    session = DummySession(list(messages))
    session.compaction = C.CompactionState(
        summary="OLD CHAT",
        first_kept_index=cut,
        kept_message_id=id(session.messages[cut]),
    )
    # Insert new system row at 0, moving the row that index names
    session.messages.insert(0, {"role": "system", "content": "NEW DOC"})

    view = C.messages_for_llm(session)
    assert session.compaction is None
    assert not any("OLD CHAT" in m.get("content", "") for m in view)

    # Follow-up compact_session summarizes from index 1 (not mid-tail)
    client = DummyClient(content="new summary")
    result = C.compact_session(session, client, window=4096, force=True)
    assert result.compacted is True
    # The prompt body in client call should summarize slice from index 1
    prompt_body = client.calls[0]["messages"][1]["content"]
    # Contains the message at index 1 (proving it summarized from index 1, not mid-tail)
    assert "SYSTEM: base" in prompt_body


def test_matched_anchor_keeps_compaction():
    messages = [_system_doc(10), _msg("user", 10), _msg("assistant", 10)]
    cut = 1
    session = DummySession(messages)
    session.compaction = C.CompactionState(
        summary="VALID SUMMARY",
        first_kept_index=cut,
        kept_message_id=id(messages[cut]),
    )
    view = C.messages_for_llm(session)
    assert session.compaction is not None
    assert any("VALID SUMMARY" in m.get("content", "") for m in view)


def test_summarizer_one_call_when_slice_fits():
    session = DummySession(_history_3x1000())
    client = DummyClient(content="test summary")
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["max_tokens"] == C._summarizer_max_out(4096)
    assert call["stream"] is False
    assert call["tools"] is None
    assert call["prepend_dev_build_system_prefix"] is False


def test_summarizer_max_out_exceeds_summary_pair_budget_on_large_windows():
    window = 32768
    assert C._summarizer_max_out(window) > C._summary_budget(window)


def test_summarizer_chunks_when_slice_exceeds_window():
    msgs = [
        _system_doc(400),
        _msg("user", 1500, text="oldest_user_turn: " + _ascii(1480)),
        _msg("assistant", 1500, text="first_asst_turn: " + _ascii(1480)),
        _msg("user", 1500, text="newest_summarized_user_turn: " + _ascii(1480)),
        _msg("assistant", 1500, text="second_asst_turn: " + _ascii(1480)),
        _msg("user", 200, text="tail_user_turn: " + _ascii(190)),
    ]
    original_contents = [m["content"] for m in msgs]
    session = DummySession(msgs)
    client = DummyClient(content="compacted summary body")
    result = C.compact_session(session, client, window=4096, force=True)

    assert result.reason == "ok"
    assert len(client.calls) >= 2
    for call in client.calls:
        req_tokens = C.estimate_tokens(call["messages"]) + call["max_tokens"] + C.gen_reserve(4096)
        assert req_tokens <= 4096

    assert "<previous-summary>" not in client.calls[0]["messages"][1]["content"]
    later_calls_with_prev = [
        c for c in client.calls[1:]
        if "<previous-summary>" in c["messages"][1]["content"] and "compacted summary body" in c["messages"][1]["content"]
    ]
    assert len(later_calls_with_prev) >= 1

    oldest_call_idx = next(i for i, c in enumerate(client.calls) if "oldest_user_turn" in c["messages"][1]["content"])
    newest_call_idx = next(i for i, c in enumerate(client.calls) if "newest_summarized_user_turn" in c["messages"][1]["content"])
    assert oldest_call_idx < newest_call_idx

    assert session.messages is msgs
    assert [m["content"] for m in session.messages] == original_contents


def test_summarizer_truncates_one_oversized_turn():
    msgs = [
        _system_doc(400),
        _msg("user", 4000, text="huge_user: " + _ascii(3990)),
        _msg("user", 200, text="tail_user: " + _ascii(190)),
    ]
    session = DummySession(msgs)
    client = DummyClient(content="summary of huge turn")
    result = C.compact_session(session, client, window=4096, force=True)

    assert result.reason == "ok"
    assert len(client.calls) >= 1
    for call in client.calls:
        req_tokens = C.estimate_tokens(call["messages"]) + call["max_tokens"] + C.gen_reserve(4096)
        assert req_tokens <= 4096

    user_bodies = [c["messages"][1]["content"] for c in client.calls]
    assert any("[turn truncated to fit summarizer]" in body for body in user_bodies)


def test_summarizer_second_chunk_failure_does_not_publish():
    class FailSecondCallClient(DummyClient):
        def request_with_tools(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            if len(self.calls) == 2:
                raise RuntimeError("second chunk failed")
            return {"content": self._content}

    msgs = [
        _system_doc(400),
        _msg("user", 1500, text="first_user_turn: " + _ascii(1480)),
        _msg("assistant", 1500, text="first_asst_turn: " + _ascii(1480)),
        _msg("user", 1500, text="second_user_turn: " + _ascii(1480)),
        _msg("assistant", 1500, text="second_asst_turn: " + _ascii(1480)),
        _msg("user", 200, text="tail_user_turn: " + _ascii(190)),
    ]
    session = DummySession(msgs)
    client = FailSecondCallClient(content="test-summary")
    result = C.compact_session(session, client, window=4096, force=True)

    assert result.reason == "failed"
    assert session.compaction is None
    assert len(client.calls) == 2


def test_summarizer_stop_between_chunks_aborts(caplog):
    checks = 0

    def _checker():
        nonlocal checks
        checks += 1
        # Check 1: before chunk 1; check 2: after chunk 1 reply; check 3: before chunk 2.
        return checks >= 3

    msgs = [
        _system_doc(400),
        _msg("user", 1500, text="first_user_turn: " + _ascii(1480)),
        _msg("assistant", 1500, text="first_asst_turn: " + _ascii(1480)),
        _msg("user", 1500, text="second_user_turn: " + _ascii(1480)),
        _msg("assistant", 1500, text="second_asst_turn: " + _ascii(1480)),
        _msg("user", 200, text="tail_user_turn: " + _ascii(190)),
    ]
    session = DummySession(msgs)
    client = DummyClient(content="test-summary")
    caplog.set_level(logging.INFO, logger="plugin.chatbot.compaction")
    result = C.compact_session(
        session, client, window=4096, force=True, cancel=_CancelWhen(_checker)
    )

    assert result.reason == "aborted"
    assert session.compaction is None
    assert len(client.calls) == 1
    if not is_release_build():  # log.info call site is stripped in release bundles
        assert "aborted before chunk" in caplog.text


def test_compact_session_summarizer_user_body_includes_focus():
    session = DummySession(_history_3x1000())
    client = DummyClient(content="test summary")
    result = C.compact_session(session, client, window=4096, focus="budget")
    assert result.compacted
    assert client.calls
    user_messages = [m for m in client.calls[0]["messages"] if m.get("role") == "user"]
    assert user_messages
    assert "budget" in user_messages[-1]["content"]


def test_summarizer_retries_after_length_or_empty_content():
    class RetryClient(DummyClient):
        def request_with_tools(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            if len(self.calls) == 1:
                return {"content": None, "finish_reason": "length"}
            return {"content": "recovered summary", "finish_reason": "stop"}

    session = DummySession(_history_3x1000())
    client = RetryClient(content="unused")
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    assert len(client.calls) == 2
    assert client.calls[0].get("chat_extra") == {"reasoning": {"effort": "low"}}
    assert client.calls[1]["max_tokens"] > client.calls[0]["max_tokens"]


def test_summarizer_retry_caps_max_tokens_to_remaining_room():
    class EmptyOnceClient(DummyClient):
        def request_with_tools(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            if len(self.calls) == 1:
                return {"content": "", "finish_reason": "length"}
            return {"content": "recovered summary", "finish_reason": "stop"}

    window = 4096
    session = DummySession(_history_3x1000())
    client = EmptyOnceClient(content="unused")
    result = C.compact_session(session, client, window=window)
    assert result.compacted is True
    assert len(client.calls) == 2
    for call in client.calls:
        assert C.estimate_tokens(call["messages"]) + call["max_tokens"] + C.gen_reserve(window) <= window
    assert client.calls[1]["max_tokens"] > client.calls[0]["max_tokens"]


def test_summarizer_skips_retry_when_chunk_leaves_no_room(caplog):
    window = 4096
    max_out = C._summarizer_max_out(window)
    reserve = C.gen_reserve(window)
    base = C._summarizer_prompt_tokens(C._summarizer_user_body("USER: ", ""))
    turn_tokens = window - reserve - max_out - base
    session = DummySession([_system_doc(400), _msg("user", turn_tokens), _msg("user", 200)])
    client = DummyClient(reply={"content": "", "finish_reason": "length"})
    caplog.set_level(logging.WARNING, logger="plugin.chatbot.compaction")
    result = C.compact_session(session, client, window=window, force=True)
    assert result.reason == "failed"
    assert session.compaction is None
    assert len(client.calls) == 1
    assert C.estimate_tokens(client.calls[0]["messages"]) + max_out + reserve == window
    assert "summarizer reply empty (attempts=1" in caplog.text


def test_summarizer_accepts_length_when_partial_content_present():
    class PartialLengthClient(DummyClient):
        def request_with_tools(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            return {"content": "partial but usable", "finish_reason": "length"}

    session = DummySession(_history_3x1000())
    client = PartialLengthClient(content="unused")
    result = C.compact_session(session, client, window=4096)
    assert result.compacted is True
    assert len(client.calls) == 1


def test_compact_session_propagates_auth_errors():
    from plugin.framework.client.auth import AuthError
    import urllib.error

    client_missing = DummyClient(error=AuthError("missing", code="missing_api_key"))
    with pytest.raises(AuthError):
        C.compact_session(DummySession(_history_3x1000()), client_missing, window=4096)

    client_401 = DummyClient(
        error=urllib.error.HTTPError(
            url="https://api.openai.com/v1/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=None,
        )
    )
    with pytest.raises(urllib.error.HTTPError):
        C.compact_session(DummySession(_history_3x1000()), client_401, window=4096)

    client_runtime = DummyClient(error=RuntimeError("summarizer down"))
    result = C.compact_session(DummySession(_history_3x1000()), client_runtime, window=4096)
    assert result.reason == "failed"


def test_compaction_auth_line_client_and_exception():
    import urllib.error

    from plugin.chatbot.compaction import auth_line_for_client, auth_line_for_error
    from plugin.framework.client.auth import AuthError
    from plugin.framework.client.llm_client import LlmClient

    empty_key_client = LlmClient(
        {"api_key": "", "model": "gpt-4o", "endpoint": "https://api.openai.com/v1"},
        ctx=None,
    )
    line = auth_line_for_client(empty_key_client)
    assert line is not None
    assert "Configure an API key" in line

    other_auth = auth_line_for_error(AuthError("bad key", code="invalid_key"))
    assert other_auth is not None
    assert "Configure an API key" not in other_auth

    http401 = auth_line_for_error(
        urllib.error.HTTPError(
            url="https://api.openai.com/v1/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=None,
        )
    )
    assert http401 is not None

    http500 = auth_line_for_error(
        urllib.error.HTTPError(
            url="https://api.openai.com/v1/chat/completions",
            code=500,
            msg="Server Error",
            hdrs=None,
            fp=None,
        )
    )
    assert http500 is None

    assert auth_line_for_error(RuntimeError("boom")) is None


def test_summary_lines_omit_slash_local():
    from plugin.chatbot.compaction import _summary_lines
    from plugin.chatbot.chat_session import SLASH_LOCAL

    lines = _summary_lines(
        [
            {"role": "assistant", "content": "Slash commands: /help", SLASH_LOCAL: True},
            {"role": "user", "content": "hello"},
        ]
    )
    assert lines == ["USER: hello"]
    assert not any("Slash commands" in line for line in lines)


@pytest.mark.parametrize("marker", ["_slash_local", "_open_transcript"])
def test_find_cut_index_skips_non_llm_rows(marker: str):
    non_llm_row = {"role": "assistant", "content": "local/open", marker: True}
    tail_user = _msg("user", 100)
    tail_asst = _msg("assistant", 100)
    messages = [
        _system_doc(100),
        _msg("user", 500),
        _msg("assistant", 500),
        non_llm_row,
        tail_user,
        tail_asst,
    ]
    keep = C.estimate_tokens([non_llm_row, tail_user, tail_asst])
    cut = C.find_cut_index(messages, keep, start_index=1)
    assert cut == 4

    session = DummySession(messages)
    session.compaction = C.CompactionState(
        summary="earlier summary",
        first_kept_index=cut,
        kept_message_id=id(messages[cut]),
    )
    view = C.messages_for_llm(session)
    roles = [m["role"] for m in view]
    assert not any(roles[i] == "user" and roles[i + 1] == "user" for i in range(len(roles) - 1))


def test_newest_assistant_tool_span_skips_trailing_slash_local():
    slash_row = {"role": "assistant", "content": "Slash commands: /help", SLASH_LOCAL: True}
    base = [
        _system_doc(10),
        _msg("user", 10),
        _assistant_tools(("c1", "read_range")),
        _tool("c1", 20),
    ]
    assert C.newest_assistant_tool_span(base + [slash_row], 1) == (2, 4)
    assert C.newest_assistant_tool_span(base + [slash_row, _msg("user", 10), slash_row], 1) == (2, 4)


@pytest.mark.parametrize("marker", [SLASH_LOCAL, OPEN_TRANSCRIPT])
def test_leading_non_llm_rows_small_history_is_nothing_to_compact(marker: str):
    row1 = {"role": "assistant", "content": "local/open 1", marker: True}
    row2 = {"role": "assistant", "content": "local/open 2", marker: True}
    messages = [_system_doc(100), row1, row2, _msg("user", 100), _msg("assistant", 100)]
    assert C.find_cut_index(messages, 10_000, 1) is None

    session = DummySession(messages)
    client = DummyClient()
    result = C.compact_session(session, client, window=131072, force=True)
    assert result.reason == "nothing_to_compact"
    assert result.compacted is False
    assert client.calls == []
    assert session.compaction is None


def test_leading_slash_rows_large_history_still_compacts():
    slash = {"role": "assistant", "content": "Slash commands: /help", SLASH_LOCAL: True}
    turns = [
        msg
        for _idx in range(6)
        for msg in (_msg("user", 3000), _msg("assistant", 3000))
    ]
    session = DummySession([_system_doc(100), slash, *turns])
    client = DummyClient()
    result = C.compact_session(session, client, window=131072, force=True)
    assert result.compacted is True
    assert len(client.calls) == 1


def test_summarize_bounded_logs_unfittable_turn(caplog):
    caplog.set_level(logging.WARNING, logger="plugin.chatbot.compaction")
    client = DummyClient()
    summary, reason = C._summarize_bounded(
        client,
        [_msg("user", 100)],
        window=512,
        max_out=512,
        previous_summary="",
        cancel=None,
        stale=lambda: False,
    )
    assert (summary, reason) == (None, "failed")
    assert client.calls == []
    assert "cannot fit the summarizer window" in caplog.text
