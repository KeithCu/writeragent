# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for plugin.framework.client.shim_helpers."""

from __future__ import annotations

from plugin.framework.client.shim_helpers import annotate_anthropic_cache, snapshot_text


def test_cache_marker_lands_before_blank_line_snapshot_block() -> None:
    """A leading blank line on the user-turn snapshot block must still be recognized as the tail block."""
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hi"},
                {"type": "text", "text": "\n\n" + snapshot_text("d")},
            ],
        }
    ]

    annotated = annotate_anthropic_cache(messages)
    parts = annotated[0]["content"]
    assert "cache_control" in parts[0]
    assert "cache_control" not in parts[1]


def test_mark_last_turn_marks_last_cacheable_block_without_mutating_input() -> None:
    """mark_last_turn skips empty text blocks and marks tool_result/image/text blocks."""
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "task"}]},
        {"role": "assistant", "content": "calling tool"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Observation:\nok"},
                {"type": "text", "text": "   "},
            ],
        },
    ]
    annotated = annotate_anthropic_cache(messages, mark_last_turn=True)
    assert annotated[2]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in annotated[2]["content"][1]
    assert "cache_control" not in messages[2]["content"][0]

    image_msgs = [
        {"role": "user", "content": [{"type": "text", "text": "task"}]},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}]},
    ]
    annotated_img = annotate_anthropic_cache(image_msgs, mark_last_turn=True)
    assert annotated_img[2]["content"][0]["cache_control"] == {"type": "ephemeral"}

    tool_msgs = [
        {"role": "user", "content": [{"type": "text", "text": "task"}]},
        {"role": "assistant", "content": "calling"},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "ok"}]}]},
    ]
    annotated_tool = annotate_anthropic_cache(tool_msgs, mark_last_turn=True)
    assert annotated_tool[2]["content"][0]["cache_control"] == {"type": "ephemeral"}
