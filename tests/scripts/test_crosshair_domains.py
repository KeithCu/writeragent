# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""CrossHair domain patches must replace the predicates @deal.pre calls."""

from __future__ import annotations

from plugin.mcp_server.cors import deal_allow_headers_ok
from plugin.mcp_server.wire_types import deal_image_b64_ok, deal_jsonrpc_failure_ok
from scripts.crosshair_domains import _patch_cors, _patch_wire_types

_LONG_HEADERS = "A" * 33
_SHORT_HEADERS = "A" * 32
_LONG_TEXT = "x" * 17
_SHORT_TEXT = "x" * 16


class _CorsModule:
    def __init__(self) -> None:
        self._HEADER_LIST_CHARS: frozenset[str] = frozenset("A")
        self.deal_allow_headers_ok = deal_allow_headers_ok


class _WireModule:
    def __init__(self) -> None:
        self.deal_jsonrpc_failure_ok = deal_jsonrpc_failure_ok
        self.deal_image_b64_ok = deal_image_b64_ok


def test_patch_cors_bounds_deal_allow_headers_ok() -> None:
    module = _CorsModule()
    _patch_cors(module)
    assert deal_allow_headers_ok(_LONG_HEADERS) is True
    assert module.deal_allow_headers_ok(_LONG_HEADERS) is False
    assert module.deal_allow_headers_ok(_SHORT_HEADERS) is True
    assert not hasattr(module, "_deal_allow_headers_ok")


def test_patch_wire_types_bounds_live_deal_predicates() -> None:
    module = _WireModule()
    _patch_wire_types(module)
    assert deal_jsonrpc_failure_ok(_LONG_TEXT, -32603) is True
    assert module.deal_jsonrpc_failure_ok(_LONG_TEXT, -32603) is False
    assert module.deal_jsonrpc_failure_ok(_SHORT_TEXT, -32603) is True
    assert deal_image_b64_ok(_LONG_TEXT, "image/png") is True
    assert module.deal_image_b64_ok(_LONG_TEXT, "image/png") is False
    assert module.deal_image_b64_ok(_SHORT_TEXT, "image/png") is True
    assert module.deal_image_b64_ok(_SHORT_TEXT) is True
    assert not hasattr(module, "_deal_jsonrpc_failure_ok")
    assert not hasattr(module, "_deal_image_b64_ok")
    assert not hasattr(module, "_deal_jsonrpc_msg_ok")
