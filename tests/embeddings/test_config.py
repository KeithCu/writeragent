# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cross-file rerank Settings."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from plugin.embeddings.config import (
    FOLDER_RERANK_MODEL_ENGLISH_SMALL,
    FOLDER_RERANK_MODEL_MULTILINGUAL,
    folder_rerank_enabled,
    folder_search_enabled,
    resolve_folder_rerank_model,
)


@pytest.mark.parametrize(
    "return_value, expected",
    [
        pytest.param(None, False, id="test_folder_search_disabled_by_default"),
        pytest.param("hybrid", True, id="test_folder_search_enabled_when_hybrid"),
        pytest.param("embeddings", False, id="test_folder_search_disabled_for_other_values"),
    ],
)
def test_folder_search_disabled_by_default(return_value, expected):
    with patch("plugin.embeddings.config.get_config", return_value=return_value):
        assert folder_search_enabled() is expected


def test_folder_rerank_enabled_reads_config():
    with patch("plugin.embeddings.config.get_config", return_value=True) as mock_bool:
        assert folder_rerank_enabled() is True
    mock_bool.assert_called_once_with("embeddings.folder_rerank_enabled")


def test_resolve_folder_rerank_model_defaults_english_small():
    with patch("plugin.embeddings.config.get_config", side_effect=lambda key: None):
        assert resolve_folder_rerank_model() == FOLDER_RERANK_MODEL_ENGLISH_SMALL


def test_resolve_folder_rerank_model_multilingual_id():

    def _cfg(key):
        if key == "embeddings.folder_rerank_model":
            return FOLDER_RERANK_MODEL_MULTILINGUAL
        return None

    with patch("plugin.embeddings.config.get_config", side_effect=_cfg):
        assert resolve_folder_rerank_model() == FOLDER_RERANK_MODEL_MULTILINGUAL


def test_resolve_folder_rerank_model_unknown_falls_back_to_default():

    def _cfg(key):
        if key == "embeddings.folder_rerank_model":
            return "english_small"
        return None

    with patch("plugin.embeddings.config.get_config", side_effect=_cfg):
        assert resolve_folder_rerank_model() == FOLDER_RERANK_MODEL_ENGLISH_SMALL
