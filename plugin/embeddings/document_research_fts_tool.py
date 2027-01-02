# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""document_research research_search_nearby_files tool (hybrid FTS + embeddings via RRF)."""

from __future__ import annotations

import logging
import os
from typing import Any, ClassVar

from plugin.doc.document_research import DOC_READ_STOPPED_MSG
from plugin.embeddings.embeddings_fs import ALL_INDEXABLE_EXTENSIONS
from plugin.framework.errors import ToolExecutionError, user_stopped_payload
from plugin.framework.send_cancellation import SendCancelled, is_cancelled
from plugin.framework.tool import ToolBase, ToolContext
from plugin.framework import url_utils

log = logging.getLogger(__name__)

_DEFAULT_SEARCH_K = 10
_MAX_SEARCH_K = 30
_DEFAULT_NEAR_SLOP = 10


class _FolderHybridSearchCancelled(Exception):
    """Stop was requested before or during folder hybrid search."""


class _FolderHybridSearchFailed(Exception):
    message: str

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SearchNearbyFiles(ToolBase):
    """Hybrid keyword + semantic search over indexed paragraphs in the active document folder."""

    name: str | None = "research_search_nearby_files"
    description: str = (
        "Search the active folder index (keyword BM25/NEAR + semantic embeddings, fused ranking). "
        "Returns ranked doc_url, score, snippet, and optional para_index hint. "
        "Use for cross-file discovery when filenames are unknown."
    )
    tier: str = "specialized"
    specialized_domain: ClassVar[str | None] = "document_research"
    specialized_cross_cutting: ClassVar[bool] = True
    is_mutation: bool | None = False
    long_running: bool = True
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Natural-language or keyword query."},
            "k": {
                "type": "integer",
                "description": f"Maximum hits to return (default {_DEFAULT_SEARCH_K}, max {_MAX_SEARCH_K}).",
            },
            "near_slop": {
                "type": "integer",
                "description": f"Token gap for multi-word keyword leg (default {_DEFAULT_NEAR_SLOP}).",
            },
            "file_subset": {
                "type": "string",
                "description": "Optional basename token, an absolute path, or a file:// URL to restrict hits to matching files.",
            },
        },
        "required": ["query"],
    }

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        if is_cancelled(ctx.send_cancellation):
            return user_stopped_payload(DOC_READ_STOPPED_MSG)
        from plugin.embeddings.config import folder_search_enabled
        from plugin.framework.queue_executor import main

        if not folder_search_enabled():
            return self._tool_error(
                "Cross-file search is disabled. Enable Embeddings + FTS in Settings → Embeddings.",
                code="FOLDER_SEARCH_DISABLED",
            )

        query = kwargs.get("query")
        if not query:
            return self._tool_error("query is required")

        k_raw = kwargs.get("k", _DEFAULT_SEARCH_K)
        k = max(1, min(int(k_raw), _MAX_SEARCH_K))

        near_raw = kwargs.get("near_slop", _DEFAULT_NEAR_SLOP)
        near_slop = max(0, int(near_raw))

        file_subset = kwargs.get("file_subset")

        from plugin.doc.document_research import ListingState, resolve_listing_state
        from plugin.doc.document_research_grep import resolve_grep_candidates
        from plugin.embeddings.embeddings_cache import (
            folder_store,
            resolve_index_context,
        )
        from plugin.embeddings.embeddings_indexer import ensure_index_wakeup
        from plugin.embeddings.embedding_client import get_embedding_model
        from plugin.embeddings.embeddings_service import hybrid_search

        def _resolve_context(state: ListingState) -> dict[str, Any]:
            folder_key, db_path, meta_path, listing_root = resolve_index_context(
                ctx.ctx, ctx.doc, listing_root=state.listing_root
            )
            if folder_key is None or db_path is None or meta_path is None:
                return {"error": listing_root or "No folder context"}

            store = folder_store(listing_root, meta_path, db_path)
            looks_empty = store.is_empty

            # Hybrid search always queries vec0. A model change must not read
            # the previous table (empty, partial, or the wrong dimension).
            embedding_model = get_embedding_model()
            if not looks_empty and store.mode != "fts" and store.meta.query_blocked_for_model(embedding_model):
                looks_empty = True

            if looks_empty:
                # Start the build even when file_subset is refused below.
                ensure_index_wakeup(ctx.ctx, ctx.doc)

            allowed_urls: set[str] | None = None
            truncated_files = False
            if file_subset:
                subset = str(file_subset)
                candidates, truncated_files, err = resolve_grep_candidates(
                    ctx.ctx,
                    ctx.doc,
                    file_subset=subset,
                    state=state,
                    cancel=ctx.send_cancellation,
                )
                if err:
                    return {"error": err}
                indexable = [c for c in candidates if os.path.splitext(c["path"])[1].lower() in ALL_INDEXABLE_EXTENSIONS]
                if candidates and not indexable:
                    # An empty hit list would read as "the text is not in that file".
                    return {"error": f"{subset!r} is not a document that can be searched."}
                # The index holds only files directly inside listing_root (guess_indexable_paths).
                indexed = [c for c in indexable if os.path.dirname(c["path"]) == listing_root]
                if indexable and not indexed:
                    return {"error": f"{subset!r} is outside the indexed folder {listing_root}, so it is not searched here. Read it with research_delegate_read."}
                allowed_urls = {url_utils.path_to_file_url(c["path"]) for c in indexed}

            # A bad file_subset stays bad once the index is built, so its error comes before "indexing".
            if looks_empty:
                return {"empty": True, "folder_key": folder_key}

            return {
                "search_path": store.search_path,
                "folder_key": folder_key,
                "allowed_urls": allowed_urls,
                "truncated_files": truncated_files,
                "model": embedding_model,
            }

        # Listing, subset scan, and index wakeup hop to the main thread and raise
        # SendCancelled when Stop is requested before the hop runs.
        try:
            context_result = _resolve_context(resolve_listing_state(ctx.ctx, ctx.doc))
        except SendCancelled:
            return user_stopped_payload(DOC_READ_STOPPED_MSG)

        if "error" in context_result:
            return self._tool_error(context_result["error"])

        if context_result.get("empty"):
            return {
                "status": "indexing",
                "hits": [],
                "folder_key": context_result["folder_key"],
                "stale": True,
                "message": "Folder index is building in the background. Retry research_search_nearby_files shortly.",
            }

        search_path = context_result["search_path"]
        filter_urls = context_result["allowed_urls"]
        model = context_result["model"]

        scope = ctx.send_cancellation

        def _wakeup() -> None:
            ensure_index_wakeup(ctx.ctx, ctx.doc)

        def _hybrid_hits(doc_url_filter: str | None) -> list[dict[str, Any]]:
            if is_cancelled(scope):
                raise _FolderHybridSearchCancelled()
            # doc_url_filter applies before LIMIT; post-filtering the global top-k loses hits outside that window.
            try:
                result = hybrid_search(
                    ctx.ctx,
                    search_path,
                    str(query),
                    k,
                    model=model,
                    near_slop=near_slop,
                    cancel=scope,
                    doc_url_filter=doc_url_filter,
                )
            except ToolExecutionError as exc:
                # The embeddings worker reports Stop as CANCELLED; trusted RPC keeps that code.
                if exc.code in ("CANCELLED", "USER_STOPPED"):
                    raise _FolderHybridSearchCancelled() from exc
                log.exception("research_search_nearby_files failed")
                raise _FolderHybridSearchFailed(str(exc)) from exc
            except Exception as exc:
                log.exception("research_search_nearby_files failed")
                raise _FolderHybridSearchFailed(str(exc)) from exc
            if result.get("error"):
                raise _FolderHybridSearchFailed(str(result["error"]))
            return list(result.get("hits") or [])

        truncated_files = bool(context_result.get("truncated_files"))
        try:
            if filter_urls is None:
                hits = _hybrid_hits(None)
            elif len(filter_urls) == 1:
                hits = _hybrid_hits(next(iter(filter_urls)))
            else:
                from plugin.doc.document_research_grep import DEFAULT_GREP_MAX_FILES

                if len(filter_urls) > DEFAULT_GREP_MAX_FILES:
                    truncated_files = True
                subset_urls = sorted(filter_urls)[:DEFAULT_GREP_MAX_FILES]
                combined: list[dict[str, Any]] = []
                for doc_url in subset_urls:
                    combined.extend(_hybrid_hits(doc_url))
                # Per-file RRF scores are rank-based, not comparable across files; order here is
                # best-effort until corpus search accepts multiple doc_url filters in one query.
                combined.sort(key=lambda hit: hit.get("score", 0), reverse=True)
                hits = combined[:k]
        except _FolderHybridSearchCancelled:
            return user_stopped_payload(DOC_READ_STOPPED_MSG)
        except _FolderHybridSearchFailed as exc:
            return self._tool_error(exc.message, code="FOLDER_HYBRID_SEARCH_ERROR")

        try:
            if main.is_current():
                _wakeup()
            else:
                main.call(_wakeup)
        except SendCancelled:
            return user_stopped_payload(DOC_READ_STOPPED_MSG)

        result: dict[str, Any] = {
            "status": "ok",
            "hits": hits,
            "folder_key": context_result["folder_key"],
            "stale": False,
        }
        if truncated_files:
            result["truncated_files"] = True
            result["hint"] = "File list hit its cap. Narrow file_subset."
        return result
