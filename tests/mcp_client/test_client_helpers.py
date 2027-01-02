# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure MCP client helpers (plugin/mcp_client/client_helpers.py)."""

from __future__ import annotations

import json

import pytest

from plugin.mcp_client.client import render_call_result
from plugin.mcp_client.client_helpers import (
    annotation_read_only_hint,
    bad_header_position,
    format_approval_arguments,
    make_tool_filter,
    names_unknown_tool,
    timeout_seconds,
    sanitize_error,
    secret_spellings,
    server_enabled,
    server_trusted,
    strip_bearer_prefix,
    strip_reserved_meta_keys,
    strip_tool_metadata_text,
    strip_unicode_tags,
    strip_unicode_tags_deep,
    truncate_head_tail,
    unresolved_env_refs,
    validate_remote_url,
)


def test_structured_content_and_meta_rendering():
    # Text only
    assert render_call_result({"content": [{"type": "text", "text": "hello"}]}) == {"result": "hello"}

    # None structured falls back to text
    assert render_call_result({"content": [{"type": "text", "text": "hello"}], "structuredContent": None}) == {
        "result": "hello"
    }

    # Empty text plus structured promotes structuredContent to result
    assert render_call_result({"content": [], "structuredContent": {"a": 1}}) == {"result": '{"a": 1}'}

    # Vendor _meta passes, reserved _meta dropped, all-reserved omits _meta
    res_vendor = render_call_result(
        {
            "content": [{"type": "text", "text": "ok"}],
            "_meta": {"com.example/trace": "123", "modelcontextprotocol.org/token": "drop", "mcp.dev/y": "drop"},
        }
    )
    assert res_vendor["_meta"] == {"com.example/trace": "123"}

    res_all_reserved = render_call_result(
        {
            "content": [{"type": "text", "text": "ok"}],
            "_meta": {"modelcontextprotocol.org/foo": 1, "mcp.dev/bar": 2},
        }
    )
    assert "_meta" not in res_all_reserved

    # Dual-emit suppresses structuredContent
    dual = render_call_result(
        {
            "content": [{"type": "text", "text": '{"b": 2, "a": 1}'}],
            "structuredContent": {"a": 1, "b": 2},
        }
    )
    assert "structuredContent" not in dual

    # Summary plus data keeps structuredContent
    summary = render_call_result(
        {
            "content": [{"type": "text", "text": "Found 2 items."}],
            "structuredContent": {"a": 1, "b": 2},
        }
    )
    assert summary["result"] == "Found 2 items."
    assert summary["structuredContent"] == {"a": 1, "b": 2}


def test_strip_reserved_meta_keys_prefixes():
    assert strip_reserved_meta_keys({"com.example.mcp/ok": 1, "plain": 2}) == {"com.example.mcp/ok": 1, "plain": 2}
    assert (
        strip_reserved_meta_keys(
            {
                "mcp.example/bad": 1,
                "a.modelcontextprotocol.b/bad": 2,
                "MCP.example/bad": 3,
                "ModelContextProtocol.io/bad": 4,
            }
        )
        is None
    )


def test_truncate_head_tail():
    assert truncate_head_tail("abc", 5) == "abc"
    assert truncate_head_tail("abcde", 5) == "abcde"
    out = truncate_head_tail("A" * 40 + "M" * 20 + "Z" * 60, 100, label="MCP RESULT")
    assert out.startswith("A" * 40)
    assert out.endswith("Z" * 60)
    assert "20 chars omitted out of 120 total" in out
    assert "MCP RESULT TRUNCATED" in out


def test_validate_remote_url():
    assert validate_remote_url("srv", "  https://example.com/mcp  ") == "https://example.com/mcp"
    assert validate_remote_url("srv", "http://localhost:8000/mcp") == "http://localhost:8000/mcp"
    for bad in (None, "", "ftp://example.com/mcp", "file:///etc/passwd", "http://:8080/mcp", "http://[::1/mcp", "http:///x"):
        with pytest.raises(ValueError, match="srv"):
            validate_remote_url("srv", bad)

    with pytest.raises(ValueError) as bad_scheme_exc:
        validate_remote_url("srv", "htp://u:pw12345@h/?token=abcd1234")
    assert "pw12345" not in str(bad_scheme_exc.value)
    assert "abcd1234" not in str(bad_scheme_exc.value)

    with pytest.raises(ValueError) as nfkc_exc:
        validate_remote_url("srv", "https://tok\u2100en@h/")
    assert "tok\u2100en" not in str(nfkc_exc.value)

    with pytest.raises(ValueError) as token_scheme_exc:
        validate_remote_url("srv", "s3cr3tTok:@host/mcp")
    assert "s3cr3ttok" not in str(token_scheme_exc.value).lower()


def test_bad_header_position():
    assert bad_header_position({"headers": {"X-Ok": "v", "X Bad": "v"}}) == 2
    assert bad_header_position({"headers": {"X-Ok": "v", "Authorization": "Bearer x"}}) is None
    assert bad_header_position({}) is None
    assert bad_header_position({"headers": ["X-Ok"]}) is None


def test_timeout_seconds():
    assert timeout_seconds("120", 60.0) == 120.0
    assert timeout_seconds("bad", 60.0) == 60.0
    assert timeout_seconds(float("nan"), 60.0) == 60.0
    assert timeout_seconds(float("inf"), 60.0) == 60.0
    assert timeout_seconds(10**400, 60.0) == 60.0
    assert timeout_seconds(-5, 60.0) == 1.0


def test_server_enabled_and_trusted():
    assert server_enabled({"enabled": "false"}) is False
    assert server_enabled({"enabled": 0}) is False
    assert server_enabled({"enabled": "maybe"}) is False
    assert server_enabled({"enabled": []}) is False
    assert server_enabled({}) is True
    assert server_enabled({"enabled": None}) is True
    assert server_enabled({"enabled": " YES "}) is True

    assert server_trusted({"trust": "full"}) is True
    assert server_trusted({}) is False
    assert server_trusted({"trust": "untrusted"}) is False
    assert server_trusted({"trust": "FULL"}) is False
    assert server_trusted({"trust": "bogus"}) is False


def test_annotation_read_only_hint():
    assert annotation_read_only_hint({"annotations": {"readOnlyHint": True}}) is True
    assert annotation_read_only_hint({"annotations": {"read_only_hint": True}}) is True
    assert annotation_read_only_hint({"annotations": {"readOnlyHint": "true"}}) is False
    assert annotation_read_only_hint({}) is False


def test_sanitize_error_redacts_credentials():
    for secret in ("ghp_abcdef123456", "sk-proj-abc123", "Bearer my-secret-jwt", "token=xyz123"):
        cleaned = sanitize_error(f"failed with {secret} here")
        assert secret not in cleaned
        assert "[REDACTED]" in cleaned


def test_strip_unicode_tags_and_bidi():
    scotland_flag = "\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"
    smuggled = "\U000E0069\U000E0067\U000E006E"
    assert strip_unicode_tags(f"hi {scotland_flag} {smuggled}!") == f"hi {scotland_flag} !"
    assert strip_tool_metadata_text("a\u202eb\u2066c\U000E0041") == "abc"
    assert strip_unicode_tags_deep({"k\U000E0041": ["v\U000E0042", 1]}) == {"k": ["v", 1]}


def test_name_filters():
    empty_inc = make_tool_filter("s", {"tools": {"include": []}})
    assert empty_inc("anything") is False

    glob_inc = make_tool_filter("s", {"tools": {"include": ["nextcloud_*"], "exclude": ["nextcloud_list"]}})
    assert glob_inc("nextcloud_list") is True
    assert glob_inc("weather") is False

    exc_only = make_tool_filter("s", {"tools": {"exclude": ["*_secret"]}})
    assert exc_only("read_secret") is False
    assert exc_only("read_public") is True

    bad_inc = make_tool_filter("s", {"tools": {"include": {"x": 1}, "exclude": ["*_secret"]}})
    assert bad_inc("read_secret") is False
    assert bad_inc("read_public") is True


def test_strip_bearer_prefix():
    assert strip_bearer_prefix("  Bearer abc123  ") == "abc123"
    assert strip_bearer_prefix("bearer xyz") == "xyz"
    assert strip_bearer_prefix("abc123") == "abc123"


def test_unresolved_env_refs():
    assert unresolved_env_refs({"url": "https://${HOST}/mcp", "headers": {"Authorization": "Bearer ${env:TOKEN}"}}) == [
        "HOST",
        "env:TOKEN",
    ]


def test_format_approval_arguments():
    args = {"msg": "hi\u202e\x85there", "n": 1}
    card = format_approval_arguments(args)
    assert "\\u202e" in card
    assert "\\u0085" in card
    assert json.loads(card) == args

    big = format_approval_arguments({"big": "x" * 5000})
    assert len(big) <= 1200
    assert big.endswith("\n... [arguments truncated]")


@pytest.mark.parametrize(
    ("tool", "text", "expected"),
    [
        ("foo", "Unknown tool: foo", True),
        ("foo", "MCP error -32602: Tool foo not found", True),
        ("foo", "MCP server 'h' error: Unknown tool: foo", True),
        ("foo", "Unknown tool: 'foo'", True),
        ("a.b", "Unknown tool: a.b", True),
        ("foo", "Unknown tool: foobar", False),
        ("foo", "file not found", False),
        ("foo", "Tool foo failed: file not found", False),
        ("a.b", "Unknown tool: axb", False),
        ("foo", "Tool foo disabled", False),
    ],
)
def test_names_unknown_tool(tool, text, expected):
    assert names_unknown_tool(tool, text) is expected


def test_format_approval_arguments_masks_secret_keys():
    from plugin.mcp_client.client_helpers import format_approval_arguments

    out = format_approval_arguments({"apiKey": "secret-val", "query": "hello"})
    assert "<redacted>" in out
    assert "secret-val" not in out
    assert "hello" in out


def test_restore_masked_puts_real_values_back_only_where_unchanged():
    from plugin.framework.logging import redact_sensitive_payload_for_log
    from plugin.mcp_client.client_helpers import restore_masked

    original = {
        "apiKey": "real-key",
        "nested": {"password": "real-pw", "keep": "x"},
        "items": [{"token": "t-1"}, {"token": "t-2"}],
    }
    shown = redact_sensitive_payload_for_log(original)
    edited = {
        "apiKey": "<redacted>",
        "nested": {"password": "user-new-pw", "keep": "y"},
        "items": [{"token": "<redacted>"}, {"token": "user-t-2"}],
    }
    restored = restore_masked(edited, original, shown)
    assert restored == {
        "apiKey": "real-key",
        "nested": {"password": "user-new-pw", "keep": "y"},
        "items": [{"token": "t-1"}, {"token": "user-t-2"}],
    }


def test_restore_masked_distinguishes_bool_int_and_float():
    from plugin.mcp_client.client_helpers import restore_masked

    original = {"flag": 1, "zero": 0, "ratio": 1, "items": [1, 0], "apiKey": "real-key"}
    shown = {"flag": 1, "zero": 0, "ratio": 1, "items": [1, 0], "apiKey": "<redacted>"}
    edited = {"flag": True, "zero": False, "ratio": 1.0, "items": [True, 0.0], "apiKey": "<redacted>"}
    restored = restore_masked(edited, original, shown)
    assert restored == {"flag": True, "zero": False, "ratio": 1.0, "items": [True, 0.0], "apiKey": "real-key"}
    assert type(restored["flag"]) is bool
    assert type(restored["zero"]) is bool
    assert type(restored["ratio"]) is float
    assert type(restored["items"][0]) is bool
    assert type(restored["items"][1]) is float


def test_secret_spellings_cover_escaped_forms():
    secret = 'a"b\\c/d\ne'
    spellings = secret_spellings(secret)
    assert secret in spellings
    assert json.dumps(secret)[1:-1] in spellings
    assert json.dumps(secret)[1:-1].replace("/", r"\/") in spellings
