# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later


from collections.abc import Callable

from plugin.framework.client import stream_normalizer as sn
from plugin.framework.client.response_normalizers import normalize_message_content
from plugin.framework.client.stream_normalizer import extract_thinking_from_delta, iterate_sse
from plugin.tests.testing_utils import create_mock_http_response
import pytest


@pytest.mark.parametrize(
    "value, value_2, expected",
    [
        # Ollama OpenAI-compat streams Qwen3 thinking on delta.reasoning, not reasoning_content.
        pytest.param("reasoning", "Let me think about this...", "Let me think about this...", id="test_extract_thinking_from_delta_reasoning_field"),
        pytest.param("reasoning_content", "Chain of thought here.", "Chain of thought here.", id="test_extract_thinking_from_delta_reasoning_content_field"),
    ],
)
def test_extract_thinking_from_delta_reasoning_field(value, value_2, expected):
    chunk = {"choices": [{"delta": {value: value_2}}]}
    assert extract_thinking_from_delta(chunk) == expected

def test_extract_thinking_from_delta_prefers_reasoning_content_over_reasoning():
    chunk = {
        "choices": [
            {
                "delta": {
                    "reasoning_content": "official trace",
                    "reasoning": "ollama trace",
                }
            }
        ]
    }
    assert extract_thinking_from_delta(chunk) == "official trace"


def test_extract_thinking_from_delta_nested_delta_only():
    delta = {"thinking": "native thinking chunk"}
    assert extract_thinking_from_delta(delta) == "native thinking chunk"


def test_extract_thinking_from_delta_empty_when_no_fields():
    assert extract_thinking_from_delta({"choices": [{"delta": {"content": "hello"}}]}) == ""


@pytest.mark.parametrize(
    "value, value_2, expected",
    [
        pytest.param("text", "Let me think", "Let me think", id="test_extract_thinking_from_delta_reasoning_details_text"),
        # OpenRouter may send type/format/index before text arrives (pydantic-ai#3658).
        pytest.param("format", "anthropic-claude-v1", "", id="test_extract_thinking_from_delta_reasoning_details_metadata_only"),
    ],
)
def test_extract_thinking_from_delta_reasoning_details_text(value, value_2, expected):
    chunk = {
        "choices": [
            {
                "delta": {
                    "reasoning_details": [
                        {"type": "reasoning.text", value: value_2, "index": 0},
                    ]
                }
            }
        ]
    }
    assert extract_thinking_from_delta(chunk) == expected

def test_extract_thinking_from_delta_nested_choices_one_level_only():
    """Pathological nested choices: one normalize step, no recursion hang."""
    chunk = {"choices": [{"delta": {"choices": [{"delta": {"reasoning": "deep"}}]}}]}
    assert extract_thinking_from_delta(chunk) == ""


def test_normalize_message_content_shapes():
    assert normalize_message_content(None) is None
    assert normalize_message_content("plain text") == "plain text"
    assert normalize_message_content(123) == "123"
    assert normalize_message_content(["hello", " world"]) == "hello world"
    assert normalize_message_content([{"type": "text", "text": "foo"}, {"type": "text", "text": "bar"}]) == "foobar"
    assert normalize_message_content(["prefix: ", {"type": "text", "text": "mixed"}]) == "prefix: mixed"
    assert normalize_message_content([{"type": "image_url"}]) is None


def test_normalize_message_content_ignores_non_string_text():
    assert normalize_message_content([{"type": "text", "text": {"nested": 1}}, {"type": "text", "text": "ok"}]) == "ok"
    assert normalize_message_content([{"type": "text", "text": {"nested": 1}}]) == ""


def test_extract_reasoning_replay_reasoning_content_only():
    replay = sn.extract_reasoning_replay_from_response(
        sync_message={"reasoning_content": "trace-a"},
    )
    assert replay == {"reasoning_content": "trace-a"}


def test_extract_reasoning_replay_reasoning_details_and_string():
    """Sync path prefers reasoning_details; does not also echo reasoning string."""
    replay = sn.extract_reasoning_replay_from_response(
        sync_message={
            "reasoning": "also",
            "reasoning_details": [{"type": "reasoning.text", "text": "step", "index": 0}],
        },
    )
    assert replay == {"reasoning_details": [{"type": "reasoning.text", "text": "step", "index": 0}]}


def test_accumulate_streaming_thinking_concatenates_chunks():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    for piece in ("Let me ", "check ", "the weather."):
        sn.accumulate_streaming_thinking(parts, meta, {"reasoning_content": piece})
    assert "".join(parts) == "Let me check the weather."
    assert meta["source"] == "reasoning_content"


def test_extract_reasoning_replay_one_block_reasoning_details():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {"reasoning_details": [{"type": "reasoning.text", "format": "anthropic-claude-v1", "index": 0}]},
    )
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {"reasoning_details": [{"type": "reasoning.text", "text": "Let me ", "format": "unknown", "index": 0}]},
    )
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {"reasoning_details": [{"type": "reasoning.text", "text": "think.", "format": "unknown", "index": 0}]},
    )
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert "reasoning" not in replay
    assert len(replay["reasoning_details"]) == 1
    assert replay["reasoning_details"][0]["text"] == "Let me think."
    assert replay["reasoning_details"][0]["format"] == "anthropic-claude-v1"


def test_extract_reasoning_replay_one_block_reasoning_string():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    sn.accumulate_streaming_thinking(parts, meta, {"reasoning": "Let me "})
    sn.accumulate_streaming_thinking(parts, meta, {"reasoning": "think."})
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {"reasoning": "Let me think."}
    assert "reasoning_details" not in replay


def test_extract_reasoning_replay_streaming_ignores_snapshot():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    sn.accumulate_streaming_thinking(parts, meta, {"reasoning_details": [{"type": "reasoning.text", "text": "a", "index": 0}]})
    replay = sn.extract_reasoning_replay_from_response(
        streaming_text="".join(parts),
        streaming_meta=meta,
        sync_message={
            "reasoning": "duplicate",
            "reasoning_details": [
                {"type": "reasoning.text", "text": "b", "index": 0},
                {"type": "reasoning.text", "text": "c", "index": 0},
            ],
        },
    )
    assert replay == {"reasoning_details": [{"type": "reasoning.text", "text": "a", "index": 0}]}


def test_merge_reasoning_details_merges_same_index():
    merged = sn._merge_reasoning_details(
        [
            {"type": "reasoning.text", "text": "Let me ", "format": "unknown", "index": 0},
            {"type": "reasoning.text", "text": "think.", "format": "unknown", "index": 0},
        ]
    )
    assert len(merged) == 1
    assert merged[0]["text"] == "Let me think."
    assert merged[0]["format"] == "unknown"


def test_merge_reasoning_details_preserves_signature_from_later_fragment():
    merged = sn._merge_reasoning_details(
        [
            {"type": "reasoning.text", "text": "step ", "index": 0},
            {"type": "reasoning.text", "text": "two", "index": 0, "signature": "sig-abc"},
        ]
    )
    assert merged[0]["text"] == "step two"
    assert merged[0]["signature"] == "sig-abc"


def test_merge_reasoning_details_concatenates_encrypted_data():
    merged = sn._merge_reasoning_details(
        [
            {"type": "reasoning.encrypted", "data": "abc", "format": "anthropic-claude-v1", "index": 1},
            {"type": "reasoning.encrypted", "data": "def", "format": "anthropic-claude-v1", "index": 1},
        ]
    )
    assert len(merged) == 1
    assert merged[0]["data"] == "abcdef"
    assert merged[0]["format"] == "anthropic-claude-v1"


def test_streaming_replay_includes_encrypted_with_text():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {"reasoning_details": [{"type": "reasoning.text", "text": "think", "index": 0, "format": "anthropic-claude-v1"}]},
    )
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {
            "reasoning_details": [
                {
                    "type": "reasoning.encrypted",
                    "data": "opaque-blob",
                    "format": "anthropic-claude-v1",
                    "index": 1,
                    "id": "enc-1",
                }
            ]
        },
    )
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert len(replay["reasoning_details"]) == 2
    assert replay["reasoning_details"][0]["type"] == "reasoning.text"
    assert replay["reasoning_details"][0]["text"] == "think"
    assert replay["reasoning_details"][1]["type"] == "reasoning.encrypted"
    assert replay["reasoning_details"][1]["data"] == "opaque-blob"


def test_streaming_replay_encrypted_only():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {
            "reasoning_details": [
                {"type": "reasoning.encrypted", "data": "only-encrypted", "format": "google-gemini-v1", "index": 0}
            ]
        },
    )
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {"type": "reasoning.encrypted", "data": "only-encrypted", "format": "google-gemini-v1", "index": 0}
        ]
    }


def test_extract_reasoning_replay_disabled():
    old = sn.PRESERVE_REASONING_IN_SESSION
    try:
        sn.PRESERVE_REASONING_IN_SESSION = False
        assert sn.extract_reasoning_replay_from_response(sync_message={"reasoning": "x"}) == {}
    finally:
        sn.PRESERVE_REASONING_IN_SESSION = old


def test_reasoning_replay_from_assistant_response():
    response = {
        "role": "assistant",
        "content": "hi",
        "reasoning": "think",
        "tool_calls": [{"id": "1"}],
    }
    assert sn.reasoning_replay_from_assistant_response(response) == {"reasoning": "think"}


def test_think_tag_stream_splitter_simple():
    splitter = sn.ThinkTagStreamSplitter()
    out = splitter.feed("Hello <think>analyzing formula</think> world")
    assert out == [
        (False, "Hello "),
        (True, "analyzing formula"),
        (False, " world"),
    ]
    assert splitter.flush() == []


def test_think_tag_stream_splitter_chunk_boundaries():
    splitter = sn.ThinkTagStreamSplitter()
    # Tag split across multiple chunk feeds
    out1 = splitter.feed("Result: <th")
    assert out1 == [(False, "Result: ")]
    out2 = splitter.feed("ink>internal reasoning")
    assert out2 == [(True, "internal reasoning")]
    out3 = splitter.feed("</th")
    assert out3 == []
    out4 = splitter.feed("ink>42")
    assert out4 == [(False, "42")]
    assert splitter.flush() == []


def test_think_tag_stream_splitter_no_tags():
    splitter = sn.ThinkTagStreamSplitter()
    assert splitter.feed("Normal plain text stream.") == [(False, "Normal plain text stream.")]
    assert splitter.flush() == []


def test_think_tag_stream_splitter_unclosed_tag():
    splitter = sn.ThinkTagStreamSplitter()
    out1 = splitter.feed("<think>started thinking but never finished")
    assert out1 == [(True, "started thinking but never finished")]
    out2 = splitter.flush()
    assert out2 == []


def test_think_tag_stream_splitter_trailing_buffer_flush():
    splitter = sn.ThinkTagStreamSplitter()
    out1 = splitter.feed("Value is <")
    assert out1 == []
    out2 = splitter.flush()
    assert out2 == [(False, "Value is <")]


@pytest.mark.parametrize(
    "value, expected, expected_2",
    [
        pytest.param("<think>step 1\nstep 2</think>The final answer is 42.", "The final answer is 42.", "step 1\nstep 2", id="test_strip_think_tags"),
        pytest.param("<think>only thinking here", "", "only thinking here", id="test_strip_think_tags_unclosed"),
    ],
)
def test_strip_think_tags(value, expected, expected_2):
    clean, thinking = sn.strip_think_tags(value)
    assert clean == expected
    assert thinking == expected_2


def test_strip_think_tags_no_tags():
    clean, thinking = sn.strip_think_tags("Direct output without tags.")
    assert clean == "Direct output without tags."
    assert thinking is None

@pytest.mark.parametrize(
    ("same_index", "expected_fn"),
    [
        pytest.param(False, lambda n: [f"x{i}" for i in range(n)], id="distinct_indices"),
        pytest.param(True, lambda n: ["x" * n], id="same_index_merged"),
    ],
)
def test_streaming_replay_encrypted_fragments_past_shape_dim(
    same_index: bool, expected_fn: Callable[[int], list[str]]
) -> None:
    from plugin.framework.deal_shim import DEAL_MAX_SHAPE_DIM

    n = DEAL_MAX_SHAPE_DIM + 1
    meta = {
        "source": "reasoning_details",
        "detail_fragments": [
            {"type": "reasoning.encrypted", "data": "x" if same_index else f"x{i}", "index": 0 if same_index else i}
            for i in range(n)
        ],
    }
    replay = sn._streaming_replay("", meta)
    assert isinstance(replay, dict)
    details = replay.get("reasoning_details", [])
    assert [d["data"] for d in details] == expected_fn(n)


def test_iterate_sse_skips_comments_blanks_and_keeps_data_and_raw_json():
    """SSE comments / blank lines are dropped; data: and raw JSON lines are payloads."""
    stream = create_mock_http_response(
        sse_lines=[
            b": keep-alive",
            b"",
            b'data: {"choices": [{"delta": {"content": "Hi"}}]}',
            b"data: [DONE]",
            b'{"choices": [{"delta": {"content": "raw"}}]}',
        ]
    )
    assert list(iterate_sse(stream)) == [
        '{"choices": [{"delta": {"content": "Hi"}}]}',
        "[DONE]",
        '{"choices": [{"delta": {"content": "raw"}}]}',
    ]


def test_iterate_sse_truncated_and_non_utf8_lines_still_yield_later_payloads():
    """A truncated data: line is still yielded (JSON decode is the client's job)."""
    stream = create_mock_http_response(
        sse_lines=[
            b'data: {"choices": [{"delta": {"content": "hel',
            b'data: {"choices": [{"delta": {"content": "lo"}}]}',
            b"data: [DONE]",
        ]
    )
    payloads = list(iterate_sse(stream))
    assert payloads[0].startswith('{"choices":')
    assert '"hel' in payloads[0]
    assert payloads[1] == '{"choices": [{"delta": {"content": "lo"}}]}'
    assert payloads[2] == "[DONE]"


def test_iterate_sse_replaces_invalid_utf8():
    stream = create_mock_http_response(sse_lines=[b"data: caf\xff", b"data: [DONE]"])
    assert list(iterate_sse(stream)) == ["caf\ufffd", "[DONE]"]


def test_streaming_replay_reasoning_details_not_truncated_preserves_signature():
    long_text = "R" * 32010
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {
            "reasoning": long_text,
            "reasoning_details": [
                {"type": "reasoning.text", "text": long_text, "format": "anthropic-claude-v1", "index": 0}
            ],
        },
    )
    sn.accumulate_streaming_thinking(
        parts,
        meta,
        {
            "reasoning_details": [
                {"type": "reasoning.text", "signature": "sig-full-123", "format": "anthropic-claude-v1", "index": 0}
            ]
        },
    )
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    details = replay.get("reasoning_details", [])
    assert len(details) == 1
    assert details[0]["type"] == "reasoning.text"
    assert len(details[0]["text"]) == 32010
    assert details[0]["signature"] == "sig-full-123"


def test_streaming_replay_keeps_each_signed_reasoning_block():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    deltas = [
        {
            "reasoning": "A1",
            "reasoning_details": [
                {"type": "reasoning.text", "text": "A1", "format": "anthropic-claude-v1", "index": 0}
            ],
        },
        {
            "reasoning_details": [
                {"type": "reasoning.text", "signature": "sigA", "format": "anthropic-claude-v1", "index": 0}
            ]
        },
        {
            "reasoning_details": [
                {"type": "reasoning.encrypted", "data": "RED", "format": "anthropic-claude-v1", "index": 1}
            ]
        },
        {
            "reasoning": "B1",
            "reasoning_details": [
                {"type": "reasoning.text", "text": "B1", "format": "anthropic-claude-v1", "index": 2}
            ],
        },
        {
            "reasoning_details": [
                {"type": "reasoning.text", "signature": "sigB", "format": "anthropic-claude-v1", "index": 2}
            ]
        },
    ]
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {
                "type": "reasoning.text",
                "text": "A1",
                "format": "anthropic-claude-v1",
                "index": 0,
                "signature": "sigA",
            },
            {
                "type": "reasoning.encrypted",
                "data": "RED",
                "format": "anthropic-claude-v1",
                "index": 1,
            },
            {
                "type": "reasoning.text",
                "text": "B1",
                "format": "anthropic-claude-v1",
                "index": 2,
                "signature": "sigB",
            },
        ]
    }


def test_streaming_replay_keeps_summary_blocks_unmodified():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    deltas = [
        {
            "reasoning_details": [
                {
                    "type": "reasoning.summary",
                    "summary": "S0",
                    "id": "rs_1",
                    "format": "openai-responses-v1",
                    "index": 0,
                }
            ]
        },
        {
            "reasoning_details": [
                {
                    "type": "reasoning.summary",
                    "summary": "S1",
                    "id": "rs_1",
                    "format": "openai-responses-v1",
                    "index": 1,
                }
            ]
        },
        {
            "reasoning_details": [
                {
                    "type": "reasoning.encrypted",
                    "data": "ENC",
                    "id": "rs_1",
                    "format": "openai-responses-v1",
                    "index": 2,
                }
            ]
        },
    ]
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {
                "type": "reasoning.summary",
                "summary": "S0",
                "id": "rs_1",
                "format": "openai-responses-v1",
                "index": 0,
            },
            {
                "type": "reasoning.summary",
                "summary": "S1",
                "id": "rs_1",
                "format": "openai-responses-v1",
                "index": 1,
            },
            {
                "type": "reasoning.encrypted",
                "data": "ENC",
                "id": "rs_1",
                "format": "openai-responses-v1",
                "index": 2,
            },
        ]
    }


@pytest.mark.parametrize(
    ("deltas", "expected"),
    [
        pytest.param(
            [
                {"reasoning_details": [{"type": "reasoning.text", "format": "anthropic-claude-v1", "index": 0}]},
                {"reasoning_details": [{"type": "reasoning.text", "text": "Let me ", "format": "unknown", "index": 0}]},
                {"reasoning_details": [{"type": "reasoning.text", "text": "think.", "format": "unknown", "index": 0}]},
                {"reasoning_details": [{"type": "reasoning.text", "signature": "sig-0", "format": "unknown", "index": 0}]},
            ],
            {
                "reasoning_details": [
                    {
                        "type": "reasoning.text",
                        "format": "anthropic-claude-v1",
                        "index": 0,
                        "text": "Let me think.",
                        "signature": "sig-0",
                    }
                ]
            },
            id="single_block_fragments_format_and_signature",
        ),
        pytest.param(
            [
                {"thinking": "sum"},
                {"reasoning_details": [{"type": "reasoning.encrypted", "data": "e0", "index": 0}]},
                {"reasoning_details": [{"type": "reasoning.encrypted", "data": "e1", "index": 1}]},
            ],
            {
                "reasoning_details": [
                    {"index": 0, "type": "reasoning.text", "text": "sum"},
                    {"type": "reasoning.encrypted", "data": "e0", "index": 0},
                    {"type": "reasoning.encrypted", "data": "e1", "index": 1},
                ]
            },
            id="responses_thinking_with_encrypted_blobs",
        ),
        pytest.param(
            [
                {"reasoning_details": [{"type": "reasoning.text", "format": "unknown", "index": 0}]},
                {"reasoning": "hi"},
                {"reasoning": " there"},
            ],
            {
                "reasoning_details": [
                    {"type": "reasoning.text", "format": "unknown", "index": 0, "text": "hi there"}
                ]
            },
            id="metadata_only_details_with_reasoning_strings",
        ),
        pytest.param(
            [
                {"reasoning_details": [{"type": "reasoning.text", "format": "unknown", "index": 0}]},
            ],
            {},
            id="metadata_only_without_text_not_replayed",
        ),
    ],
)
def test_streaming_replay_single_block_shapes(deltas, expected):
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == expected


def test_streaming_replay_index_null_joins_and_sorts():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    deltas = [
        {"reasoning_details": [{"type": "reasoning.text", "format": "anthropic-claude-v1", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "Let me ", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "think.", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.text", "signature": "sig-0", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.encrypted", "data": "ENC0", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.encrypted", "data": "ENC1", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.encrypted", "data": "ENC2", "index": 1}]},
    ]
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {
                "type": "reasoning.text",
                "format": "anthropic-claude-v1",
                "index": None,
                "text": "Let me think.",
                "signature": "sig-0",
            },
            {"type": "reasoning.encrypted", "data": "ENC0", "index": None},
            {"type": "reasoning.encrypted", "data": "ENC1", "index": None},
            {"type": "reasoning.encrypted", "data": "ENC2", "index": 1},
        ]
    }


def test_streaming_replay_missing_index_joins_without_breaking_blocks():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    deltas = [
        {"reasoning_details": [{"type": "reasoning.text", "text": "Step "}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "one."}]},
        {"reasoning_details": [{"type": "reasoning.text", "signature": "sig-a"}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "Step "}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "two."}]},
        {"reasoning_details": [{"type": "reasoning.text", "signature": "sig-b"}]},
        {"reasoning_details": [{"type": "reasoning.encrypted", "data": "RED"}]},
        {"reasoning_details": [{"type": "reasoning.summary", "summary": "S1", "id": "rs_1"}]},
        {"reasoning_details": [{"type": "reasoning.summary", "summary": "S2", "id": "rs_2"}]},
    ]
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {"type": "reasoning.text", "text": "Step one.", "signature": "sig-a"},
            {"type": "reasoning.text", "text": "Step two.", "signature": "sig-b"},
            {"type": "reasoning.encrypted", "data": "RED"},
            {"type": "reasoning.summary", "summary": "S1", "id": "rs_1"},
            {"type": "reasoning.summary", "summary": "S2", "id": "rs_2"},
        ]
    }


def test_streaming_replay_unindexed_keeps_indexed_block_separate_and_handles_non_int_index():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    deltas = [
        {"reasoning_details": [{"type": "reasoning.text", "text": "Signed", "signature": "sig-0", "index": 0}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "Un", "index": None}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "indexed"}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "Odd", "index": "bad"}]},
    ]
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {"type": "reasoning.text", "text": "Signed", "signature": "sig-0", "index": 0},
            {"type": "reasoning.text", "text": "Unindexed", "index": None},
            {"type": "reasoning.text", "text": "Odd", "index": "bad"},
        ]
    }


def test_sync_replay_keeps_unindexed_whole_blocks_separate():
    details = [
        {"type": "reasoning.text", "text": "A"},
        {"type": "reasoning.text", "text": "B", "signature": "sig-b"},
        {"type": "reasoning.summary", "summary": "S1"},
        {"type": "reasoning.summary", "summary": "S2"},
    ]
    replay = sn.extract_reasoning_replay_from_response(sync_message={"reasoning_details": details})
    assert replay == {"reasoning_details": details}


def test_streaming_replay_second_pass_is_idempotent_for_mixed_unindexed_and_indexed():
    parts: list[str] = []
    meta = sn.new_streaming_thinking_meta()
    deltas = [
        {"reasoning_details": [{"type": "reasoning.text", "text": "A"}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "X", "index": 1}]},
        {"reasoning_details": [{"type": "reasoning.text", "text": "B"}]},
    ]
    for delta in deltas:
        sn.accumulate_streaming_thinking(parts, meta, delta)
    replay = sn.extract_reasoning_replay_from_response(streaming_text="".join(parts), streaming_meta=meta)
    assert replay == {
        "reasoning_details": [
            {"type": "reasoning.text", "text": "A"},
            {"type": "reasoning.text", "text": "B"},
            {"type": "reasoning.text", "text": "X", "index": 1},
        ]
    }
    assert sn.reasoning_replay_from_assistant_response(replay) == replay


def test_streaming_replay_string_sources_truncated_to_32k():
    long_text = "R" * 32050
    replay_content = sn._streaming_replay(long_text, {"source": "reasoning_content"})
    assert len(replay_content["reasoning_content"]) == 32000

    replay_reasoning = sn._streaming_replay(long_text, {"source": "reasoning"})
    assert len(replay_reasoning["reasoning"]) == 32000


def test_streaming_replay_zero_max_chars_unlimited(monkeypatch):
    monkeypatch.setattr(sn, "PRESERVE_REASONING_MAX_CHARS", 0)
    long_text = "R" * 35000
    replay = sn._streaming_replay(long_text, {"source": "reasoning"})
    assert len(replay["reasoning"]) == 35000


def test_thinking_text_from_delta_handles_none_and_non_string():
    delta = {
        "reasoning_details": [
            {"type": "reasoning.text", "text": None},
            {"type": "reasoning.text", "text": 5},
            {"type": "reasoning.summary", "summary": None},
        ]
    }
    assert sn._thinking_text_from_delta(delta) == ""


def test_strip_think_tags_close_only():
    clean, thinking = sn.strip_think_tags("because I said so</think>The answer is 4.")
    assert clean == "The answer is 4."
    assert thinking == "because I said so"


def test_think_tag_stream_splitter_close_only_split_across_chunks():
    splitter = sn.ThinkTagStreamSplitter()
    out1 = splitter.feed("because I said so</th")
    assert out1 == []
    out2 = splitter.feed("ink>The answer is 4.")
    assert out2 == [(True, "because I said so"), (False, "The answer is 4.")]
    assert splitter.flush() == []


def test_think_tag_stream_splitter_close_only_split_after_lt():
    splitter = sn.ThinkTagStreamSplitter()
    assert splitter.feed("reasoning here<") == []
    assert splitter.feed("/think>Answer") == [(True, "reasoning here"), (False, "Answer")]
    assert splitter.flush() == []


def test_think_tag_stream_splitter_literal_lt_across_chunks():
    splitter = sn.ThinkTagStreamSplitter()
    assert splitter.feed("x <") == []
    assert splitter.feed(" y") == [(False, "x < y")]
    assert splitter.flush() == []


def test_think_tag_splitter_partial_close_is_content():
    splitter = sn.ThinkTagStreamSplitter()
    out1 = splitter.feed("<p>Hello</")
    assert out1 == []
    out2 = splitter.feed("p> world")
    assert out2 == [(False, "<p>Hello</p> world")]
    assert splitter.flush() == []


def test_think_tag_splitter_partial_close_flush_is_content():
    splitter = sn.ThinkTagStreamSplitter()
    out1 = splitter.feed("<p>Hello</")
    assert out1 == []
    assert splitter.flush() == [(False, "<p>Hello</")]


def test_think_tag_splitter_literal_close_after_open_is_content():
    splitter = sn.ThinkTagStreamSplitter()
    out = splitter.feed("<think>hidden</think>Explain the </think> tag")
    assert out == [
        (True, "hidden"),
        (False, "Explain the </think> tag"),
    ]
    assert splitter.flush() == []


def test_strip_think_tags_repeated_close_only():
    clean, thinking = sn.strip_think_tags("a</think>b</think>c")
    assert clean == "c"
    assert thinking == "a\n\nb"


def test_strip_think_tags_literal_close_after_real_block():
    clean, thinking = sn.strip_think_tags("Explain the </think> tag after <think>hidden</think> done")
    assert thinking == "hidden"
    assert "Explain the </think> tag after" in clean
    assert "done" in clean
