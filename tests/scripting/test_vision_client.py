# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.scripting.client.vision_client."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.constants import WORKER_POOL_VISION
from plugin.scripting.client import run_vision
from plugin.scripting.config_limits import DOCLING_WORKER_TIMEOUT_SEC, VISION_WORKER_TIMEOUT_SEC


@pytest.fixture
def ctx():
    return MagicMock()


def test_run_vision_uses_docling_timeout_by_default(ctx):
    worker_result = {
        "status": "ok",
        "helper": "extract_text",
        "full_text": "hi",
        "regions": [],
        "warnings": [],
    }
    spec = {"helper": "extract_text", "params": {}}
    image = b"png-bytes"

    with patch("plugin.scripting.client.run_trusted_worker_action", return_value=worker_result) as mock_run:
        result = run_vision(ctx, spec, image, context={"source": "selection"})

    assert result["full_text"] == "hi"
    mock_run.assert_called_once()
    assert mock_run.call_args.kwargs["worker_pool"] == WORKER_POOL_VISION
    assert mock_run.call_args.kwargs["timeout_sec"] == DOCLING_WORKER_TIMEOUT_SEC
    assert mock_run.call_args.kwargs["timeout_sec"] != VISION_WORKER_TIMEOUT_SEC


def test_run_vision_uses_paddle_timeout_when_engine_paddle(ctx):
    worker_result = {"status": "ok", "helper": "extract_text", "full_text": "hi"}
    spec = {"helper": "extract_text", "params": {"engine": "paddle"}}

    with patch("plugin.scripting.client.run_trusted_worker_action", return_value=worker_result) as mock_run:
        run_vision(ctx, spec, b"png")

    assert mock_run.call_args.kwargs["timeout_sec"] == VISION_WORKER_TIMEOUT_SEC


def test_run_vision_uses_config_worker_timeout(ctx):
    worker_result = {"status": "ok", "helper": "extract_text", "full_text": "hi"}
    spec = {"helper": "extract_text", "params": {}}

    with (
        patch("plugin.scripting.client.get_config", return_value=999),
        patch("plugin.scripting.client.run_trusted_worker_action", return_value=worker_result) as mock_run,
    ):
        run_vision(ctx, spec, b"png")

    assert mock_run.call_args.kwargs["timeout_sec"] == 999


def test_run_vision_non_dict_spec_uses_long_budget(ctx):
    worker_result = {"status": "ok", "helper": "extract_text", "full_text": "hi"}
    with (
        patch("plugin.scripting.client.get_config", return_value=300),
        patch("plugin.scripting.client.run_trusted_worker_action", return_value=worker_result) as mock_run,
    ):
        result = run_vision(ctx, ["extract_text"], b"png")
    assert result["full_text"] == "hi"
    kwargs = mock_run.call_args.kwargs
    assert kwargs["helper"] == ""
    assert kwargs["params"] == {}
    assert kwargs["timeout_sec"] == DOCLING_WORKER_TIMEOUT_SEC


@pytest.mark.parametrize(
    ("params", "worker_timeout_sec", "expected"),
    [
        ({"document_timeout": 0}, 300, 300),
        ({"document_timeout": 240}, 300, 300),
        ({"document_timeout": 240.5}, 300, 301),
        ({"document_timeout": 500}, 300, 560),
        ({"document_timeout": 540}, 300, 600),
        ({"engine": "paddle", "document_timeout": 500}, 300, 120),
        ({"document_timeout": 500}, 400, 400),
        ({"document_timeout": "not-a-number"}, 300, 300),
        ({"document_timeout": float("nan")}, 300, 300),
        ({"document_timeout": float("inf")}, 300, 300),
        ({"document_timeout": float("-inf")}, 300, 300),
    ],
)
def test_run_vision_timeout_budget_for_document_timeout(ctx, params, worker_timeout_sec, expected):
    worker_result = {"status": "ok", "helper": "extract_structure", "full_text": "hi"}
    with (
        patch("plugin.scripting.client.get_config", return_value=worker_timeout_sec),
        patch("plugin.scripting.client.run_trusted_worker_action", return_value=worker_result) as mock_run,
    ):
        run_vision(ctx, {"helper": "extract_structure", "params": params}, b"png")
    assert mock_run.call_args.kwargs["timeout_sec"] == expected
