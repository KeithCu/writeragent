# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression tests for scripts/fizzbee_mcp_fuzzer.py CLI wiring."""

import sys

import pytest

from plugin.framework import prompts
import scripts.fizzbee_mcp_fuzzer as fuzzer


@pytest.mark.parametrize("app, tool", [("writer", "bookmark_create"), ("calc", "sheet_create")])
def test_cli_lists_specialized_tools(monkeypatch, app, tool):
    monkeypatch.setattr(prompts, "_prompt_catalog_domain_description", None)
    monkeypatch.setattr(prompts, "_prompt_catalog_entries", None)
    monkeypatch.setattr(sys, "argv", ["fuzzer", "--app", app, "--steps", "20"])
    real_fuzz = fuzzer.run_randomized_mcp_fuzz
    listed = set()

    def fuzz(handler, **kw):
        _status, body = handler._process_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        listed.update(t["name"] for t in body["result"]["tools"])
        return real_fuzz(handler=handler, **kw)

    monkeypatch.setattr(fuzzer, "run_randomized_mcp_fuzz", fuzz)
    assert fuzzer.main() == 0
    assert tool in listed
