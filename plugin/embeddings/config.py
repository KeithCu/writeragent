# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings helpers for per-folder corpus search and cross-encoder reranking."""

from __future__ import annotations

from plugin.framework.config import get_config


def configured_folder_search_mode() -> str:
    """Settings value, lowercased. Includes "none"."""
    return str(get_config("embeddings.folder_search_mode") or "none").strip().lower()


def folder_search_enabled() -> bool:
    """True when cross-file corpus index (FTS + embeddings) is enabled."""
    return configured_folder_search_mode() in ("hybrid", "llama_index", "zvec", "lancedb")


# LlamaIndex cross-encoder rerank (Settings: embeddings.folder_rerank_enabled / folder_rerank_model).
# English-only MS MARCO reranker — fast; pair with multilingual embeddings for non-English retrieve.
FOLDER_RERANK_MODEL_ENGLISH_SMALL = "cross-encoder/ms-marco-MiniLM-L-6-v2"
# Multilingual cross-encoder — slower, ~2.3 GB; use when folder queries are not English-only.
FOLDER_RERANK_MODEL_MULTILINGUAL = "BAAI/bge-reranker-v2-m3"
FOLDER_RERANK_MODEL_CHOICES = frozenset({FOLDER_RERANK_MODEL_ENGLISH_SMALL, FOLDER_RERANK_MODEL_MULTILINGUAL})
DEFAULT_FOLDER_RERANK_MODEL = FOLDER_RERANK_MODEL_ENGLISH_SMALL


def folder_rerank_enabled() -> bool:
    """True when LlamaIndex cross-encoder rerank is enabled in Settings."""
    return bool(get_config("embeddings.folder_rerank_enabled"))


def resolve_folder_rerank_model() -> str:
    """Resolve Settings rerank model id; unknown values fall back to English MiniLM."""
    model = str(get_config("embeddings.folder_rerank_model") or DEFAULT_FOLDER_RERANK_MODEL).strip()
    if model in FOLDER_RERANK_MODEL_CHOICES:
        return model
    return DEFAULT_FOLDER_RERANK_MODEL
