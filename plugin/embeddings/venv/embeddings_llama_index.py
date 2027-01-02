# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted venv LlamaIndex search/indexing backend.

Uses idiomatic LlamaIndex retrieval (QueryFusionRetriever + optional cross-encoder rerank)
over the existing SQLite corpus.db. Storage and ODF extraction stay WriterAgent-owned; this
module only orchestrates retrieve → rerank → tool hits.
"""
from __future__ import annotations

import importlib
import logging
import time
from typing import TYPE_CHECKING, Any, Sequence

from plugin.embeddings.venv.embeddings_cross_encoder_rerank import DEFAULT_RERANK_MODEL, resolve_rerank_model
from plugin.embeddings.venv.embeddings_retrieval_pool import MIN_FETCH_K, hybrid_retrieval_pool
from plugin.embeddings.venv.embeddings_sqlite import DEFAULT_NEAR_SLOP
from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION as SCHEMA_VERSION

if TYPE_CHECKING:
    from llama_index.core import QueryBundle  # type: ignore

log = logging.getLogger(__name__)

_FTS_LEG = "fts"
_VECTOR_LEG = "vec"


def llama_index_installed() -> bool:
    try:
        importlib.import_module("llama_index.core")
        return True
    except ImportError:
        return False


def _require_llama_index() -> None:
    if not llama_index_installed():
        raise ImportError("llama-index-core is not installed in the configured Python venv.")


def _nodes_to_tool_hits(nodes: list[Any]) -> list[dict[str, Any]]:
    """Convert LlamaIndex nodes to research_search_nearby_files-compatible hit dicts."""
    from plugin.embeddings.venv.embeddings_search_graph import public_hit_from_candidate

    hits: list[dict[str, Any]] = []
    for n in nodes:
        metadata = n.node.metadata or {}
        node_id = str(n.node.node_id or "")
        cand = {
            "chunk_id": int(node_id) if node_id.isdigit() else None,
            "doc_url": metadata.get("doc_url", ""),
            "para_index": metadata.get("para_index", 0),
            "snippet": n.node.text,
            "score": n.score or 0.0,
        }
        if metadata.get("parent_expanded"):
            cand["parent_expanded"] = True
        hit = public_hit_from_candidate(cand)
        matched_by = metadata.get("matched_by")
        if matched_by:
            if isinstance(matched_by, (list, tuple, set)):
                hit["matched_by"] = sorted({str(x) for x in matched_by})
            else:
                hit["matched_by"] = [str(matched_by)]
        hits.append(hit)
    return hits


def _sqlite_hit_to_node(hit: dict[str, Any], *, leg: str) -> Any:
    """Build a TextNode + NodeWithScore from a corpus.db hit dict."""
    from llama_index.core.schema import NodeWithScore, TextNode  # type: ignore

    raw_score = hit.get("score")
    metadata = {
        "doc_url": hit.get("doc_url", ""),
        "para_index": hit.get("para_index", 0),
        "chunk_id": hit.get("chunk_id"),
        "raw_score": raw_score,
        "matched_by": [leg],
    }
    node = TextNode(
        text=str(hit.get("snippet") or ""),
        id_=str(hit.get("chunk_id")),
        metadata=metadata,
    )
    score = float(raw_score or 0.0)
    if leg == _FTS_LEG:
        score = -score
    return NodeWithScore(node=node, score=score)


def _nodes_to_rerank_candidates(nodes: list[Any]) -> list[dict[str, Any]]:
    """Map LlamaIndex NodeWithScore rows to hybrid rerank candidate dicts."""
    candidates: list[dict[str, Any]] = []
    for item in nodes:
        node = item.node
        metadata = node.metadata or {}
        candidates.append(
            {
                "doc_url": metadata.get("doc_url", ""),
                "para_index": metadata.get("para_index", 0),
                "chunk_id": metadata.get("chunk_id"),
                "snippet": str(node.text or ""),
                "score": float(item.score or 0.0),
                "matched_by": metadata.get("matched_by"),
                "parent_expanded": metadata.get("parent_expanded"),
            }
        )
    return candidates


def _rerank_candidates_to_nodes(candidates: list[dict[str, Any]]) -> list[Any]:
    """Rebuild NodeWithScore list after cross-encoder rerank."""
    from llama_index.core.schema import NodeWithScore, TextNode  # type: ignore

    reranked: list[Any] = []
    for cand in candidates:
        metadata = {
            "doc_url": cand.get("doc_url", ""),
            "para_index": cand.get("para_index", 0),
            "chunk_id": cand.get("chunk_id"),
            "matched_by": cand.get("matched_by"),
        }
        if cand.get("parent_expanded"):
            metadata["parent_expanded"] = True
        node = TextNode(
            text=str(cand.get("snippet") or ""),
            id_=str(cand.get("chunk_id") or ""),
            metadata=metadata,
        )
        reranked.append(NodeWithScore(node=node, score=float(cand.get("score") or 0.0)))
    return reranked


def _apply_llama_index_postprocessors(
    nodes: list[Any],
    query_text: str,
    *,
    final_k: int,
    use_rerank: bool,
    rerank_model: str = DEFAULT_RERANK_MODEL,
) -> list[Any]:
    """Rerank fused nodes with shared cross-encoder loader; fall back to RRF top-k."""
    if not nodes:
        return []
    if use_rerank and final_k > 1:
        try:
            from plugin.embeddings.venv.embeddings_cross_encoder_rerank import cross_encoder_rerank_candidates

            candidates = _nodes_to_rerank_candidates(nodes)
            reranked = cross_encoder_rerank_candidates(
                query_text,
                candidates,
                model=rerank_model,
                top_n=final_k,
            )
            if reranked:
                return _rerank_candidates_to_nodes(reranked)
        except Exception:
            log.exception("CrossEncoder rerank failed; using fused top-k")
    return nodes[:final_k]


if llama_index_installed():
    from llama_index.core.base.base_retriever import BaseRetriever  # type: ignore
    from llama_index.core.embeddings import BaseEmbedding  # type: ignore
    from llama_index.core.schema import NodeWithScore, TextNode  # type: ignore
    from llama_index.core.vector_stores.types import (  # type: ignore
        BasePydanticVectorStore,
        VectorStoreQuery,
        VectorStoreQueryResult,
    )
    from pydantic import PrivateAttr

    class WriterAgentEmbedding(BaseEmbedding):  # type: ignore[valid-type, misc]  # pyright: ignore[reportGeneralTypeIssues, reportUntypedBaseClass]
        _model_name: str = PrivateAttr()

        def __init__(self, model_name: str, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._model_name = model_name

        def _get_query_embedding(self, query: str) -> list[float]:
            from plugin.embeddings.venv.embeddings_index import embed_texts

            return embed_texts(self._model_name, [query])["vectors"][0]

        def _get_text_embedding(self, text: str) -> list[float]:
            from plugin.embeddings.venv.embeddings_index import embed_texts

            return embed_texts(self._model_name, [text])["vectors"][0]

        def _get_text_embeddings(self, texts: list[str]) -> list[list[float]]:
            from plugin.embeddings.venv.embeddings_index import embed_texts

            return embed_texts(self._model_name, texts)["vectors"]

        async def _aget_query_embedding(self, query: str) -> list[float]:
            return self._get_query_embedding(query)

        async def _aget_text_embedding(self, text: str) -> list[float]:
            return self._get_text_embedding(text)

        async def _aget_text_embeddings(self, texts: list[str]) -> list[list[float]]:
            return self._get_text_embeddings(texts)

    class WriterAgentVectorStore(BasePydanticVectorStore):  # type: ignore[valid-type, misc]  # pyright: ignore[reportGeneralTypeIssues, reportUntypedBaseClass]
        stores_text: bool = True

        _db_path: str = PrivateAttr()
        _embedding_model: str = PrivateAttr()
        _build_fts: bool = PrivateAttr()
        _build_vectors: bool = PrivateAttr()

        def __init__(
            self,
            db_path: str,
            embedding_model: str,
            build_fts: bool = False,
            build_vectors: bool = True,
            **kwargs: Any,
        ) -> None:
            super().__init__(**kwargs)
            self._db_path = db_path
            self._embedding_model = embedding_model
            self._build_fts = build_fts
            self._build_vectors = build_vectors

        @property
        def client(self) -> Any:
            return None

        def add(self, nodes: Sequence[TextNode], **kwargs: Any) -> list[str]:
            from plugin.embeddings.venv.embeddings_sqlite import (
                connect_corpus_db,
                ensure_schema,
                record_model_dim,
                upsert_chunk_with_vector,
            )

            conn = connect_corpus_db(self._db_path)
            try:
                dim = len(nodes[0].embedding) if nodes and nodes[0].embedding else None
                ensure_schema(
                    conn,
                    dim=dim,
                    with_fts=self._build_fts,
                    with_vec=self._build_vectors and dim is not None,
                    model=self._embedding_model,
                )
                for node in nodes:
                    meta = node.metadata or {}
                    chunk = {
                        "doc_url": meta.get("doc_url", ""),
                        "para_index": meta.get("para_index", 0),
                        "char_start": meta.get("char_start", 0),
                        "char_end": meta.get("char_end", len(node.text)),
                        "content_hash": meta.get("content_hash", ""),
                        "file_mtime": meta.get("file_mtime", 0.0),
                        "text": node.text,
                    }
                    upsert_chunk_with_vector(
                        conn,
                        chunk,
                        node.embedding or [],
                        model=self._embedding_model,
                        with_fts=self._build_fts,
                        with_vec=self._build_vectors and bool(node.embedding),
                    )
                # LlamaIndex VectorStoreIndex._get_node_with_embedding embeds a
                # copy (llama_index/core/indices/vector_store/base.py:143-147),
                # so the dimension is known here and not on the caller's nodes.
                if self._build_vectors and dim is not None:
                    record_model_dim(conn, self._embedding_model, dim)
                conn.commit()
            finally:
                conn.close()
            return [node.node_id for node in nodes]

        def delete(self, ref_doc_id: str, **delete_kwargs: Any) -> None:
            from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, delete_chunk_ids

            conn = connect_corpus_db(self._db_path)
            try:
                rows = conn.execute("SELECT chunk_id FROM chunks WHERE doc_url = ?", (ref_doc_id,)).fetchall()
                chunk_ids = [int(row["chunk_id"]) for row in rows]
                delete_chunk_ids(conn, chunk_ids, with_fts=self._build_fts, with_vec=self._build_vectors)
                conn.commit()
            finally:
                conn.close()

        def query(self, query: VectorStoreQuery, **kwargs: Any) -> VectorStoreQueryResult:
            from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, vec0_search

            conn = connect_corpus_db(self._db_path)
            try:
                doc_filter = None
                if query.doc_ids:
                    doc_filter = query.doc_ids[0]
                elif query.filters:
                    for f in query.filters.filters:
                        if getattr(f, "key", None) == "doc_url":
                            doc_filter = f.value
                            break

                candidates = vec0_search(
                    conn,
                    query.query_embedding or [],
                    k=query.similarity_top_k,
                    model=self._embedding_model,
                    doc_url_filter=doc_filter,
                )
                nodes, similarities, ids = [], [], []
                for cand in candidates:
                    node = TextNode(
                        text=cand["snippet"],
                        id_=str(cand["chunk_id"]),
                        metadata={
                            "doc_url": cand["doc_url"],
                            "para_index": cand["para_index"],
                            "chunk_id": cand["chunk_id"],
                            "raw_score": cand["score"],
                            "matched_by": [_VECTOR_LEG],
                        },
                    )
                    nodes.append(node)
                    similarities.append(cand["score"])
                    ids.append(str(cand["chunk_id"]))
                return VectorStoreQueryResult(nodes=nodes, similarities=similarities, ids=ids)
            finally:
                conn.close()

    class WriterAgentFTSRetriever(BaseRetriever):  # type: ignore[valid-type, misc]  # pyright: ignore[reportGeneralTypeIssues, reportUntypedBaseClass]
        _db_path: str = PrivateAttr()
        _near_slop: int = PrivateAttr()
        _similarity_top_k: int = PrivateAttr()
        _doc_url_filter: str | None = PrivateAttr()

        def __init__(
            self,
            db_path: str,
            near_slop: int = DEFAULT_NEAR_SLOP,
            *,
            similarity_top_k: int = MIN_FETCH_K,
            doc_url_filter: str | None = None,
            **kwargs: Any,
        ) -> None:
            super().__init__(**kwargs)
            self._db_path = db_path
            self._near_slop = near_slop
            self._similarity_top_k = max(1, int(similarity_top_k))
            self._doc_url_filter = doc_url_filter

        def _retrieve(self, query_bundle: QueryBundle) -> list[NodeWithScore]:
            from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, fts_corpus_search

            conn = connect_corpus_db(self._db_path)
            try:
                hits = fts_corpus_search(
                    conn,
                    query_bundle.query_str,
                    k=self._similarity_top_k,
                    near_slop=self._near_slop,
                    doc_url_filter=self._doc_url_filter,
                )
                return [_sqlite_hit_to_node(hit, leg=_FTS_LEG) for hit in hits]
            finally:
                conn.close()


def _vector_retriever(
    db_path: str,
    model_name: str,
    fetch_k: int,
    doc_url_filter: str | None,
    *,
    build_fts: bool,
) -> Any:
    from llama_index.core import VectorStoreIndex  # type: ignore

    vector_store = WriterAgentVectorStore(
        db_path=db_path,
        embedding_model=model_name,
        build_fts=build_fts,
        build_vectors=True,
    )
    embed_model = WriterAgentEmbedding(model_name=model_name)
    index = VectorStoreIndex.from_vector_store(vector_store, embed_model=embed_model)
    filters = None
    if doc_url_filter:
        from llama_index.core.vector_stores.types import MetadataFilter, MetadataFilters  # type: ignore

        filters = MetadataFilters(filters=[MetadataFilter(key="doc_url", value=doc_url_filter)])
    return index.as_retriever(similarity_top_k=fetch_k, filters=filters)


def _write_meta(db_path: str, meta_path: str, model_name: str) -> int:
    """Write corpus meta, taking dim from model_metadata or the existing file."""
    from plugin.embeddings.embeddings_cache import CorpusMeta
    from plugin.embeddings.venv.embeddings_sqlite import (
        connect_corpus_db,
        corpus_chunk_count,
        stored_model_dim,
    )

    conn = connect_corpus_db(db_path)
    try:
        count = corpus_chunk_count(conn)
        stored = stored_model_dim(conn, model_name)
    finally:
        conn.close()
    meta = CorpusMeta.load(meta_path)
    dim = stored if stored is not None else meta.dim
    meta.update(
        schema_version=SCHEMA_VERSION,
        storage_backend="llama_index",
        embedding_model=model_name,
        dim=dim,
        chunk_count=count,
        updated_at=str(time.time()),
    ).save(meta_path)
    return dim


def build_writer_agent_hybrid_retriever(
    db_path: str,
    model_name: str,
    *,
    fetch_k: int,
    near_slop: int = DEFAULT_NEAR_SLOP,
    doc_url_filter: str | None = None,
) -> Any:
    """Standard LlamaIndex QueryFusionRetriever over sqlite-vec + FTS5 legs."""
    _require_llama_index()

    from llama_index.core.llms.mock import MockLLM  # type: ignore
    from llama_index.core.retrievers import QueryFusionRetriever  # type: ignore
    from llama_index.core.retrievers.fusion_retriever import FUSION_MODES  # type: ignore

    vector_retriever = _vector_retriever(db_path, model_name, fetch_k, doc_url_filter, build_fts=True)
    fts_retriever = WriterAgentFTSRetriever(
        db_path=db_path,
        near_slop=near_slop,
        similarity_top_k=fetch_k,
        doc_url_filter=doc_url_filter,
    )
    # num_queries=1 never calls the LLM, but QueryFusionRetriever still resolves
    # Settings.llm (OpenAI) when llm is omitted — pass MockLLM for offline use.
    return QueryFusionRetriever(
        retrievers=[vector_retriever, fts_retriever],
        mode=FUSION_MODES.RECIPROCAL_RANK,
        similarity_top_k=fetch_k,
        num_queries=1,
        use_async=False,
        llm=MockLLM(),
    )


def run_hybrid_retrieval_pipeline(
    db_path: str,
    query_text: str,
    k: int,
    *,
    model_name: str,
    near_slop: int = DEFAULT_NEAR_SLOP,
    doc_url_filter: str | None = None,
    use_mmr: bool = True,
    rerank_model: str | None = None,
) -> list[dict[str, Any]]:
    """Retrieve with RRF fusion, then optional cross-encoder rerank (use_mmr=True)."""
    _require_llama_index()
    query = str(query_text or "").strip()
    if not query:
        return []

    final_k, fetch_k = hybrid_retrieval_pool(k)
    fusion_retriever = build_writer_agent_hybrid_retriever(
        db_path,
        model_name,
        fetch_k=fetch_k,
        near_slop=near_slop,
        doc_url_filter=doc_url_filter,
    )
    nodes = fusion_retriever.retrieve(query)

    from plugin.embeddings.venv.embeddings_parent_hits import expand_nodes_to_parent_paragraphs

    nodes = expand_nodes_to_parent_paragraphs(db_path, nodes)

    nodes = _apply_llama_index_postprocessors(
        nodes,
        query,
        final_k=final_k,
        use_rerank=use_mmr,
        rerank_model=resolve_rerank_model(rerank_model),
    )
    return _nodes_to_tool_hits(nodes)


def llama_index_ingest(
    db_path: str,
    meta_path: str,
    model_name: str,
    rows: list[dict[str, Any]],
    *,
    delete_keys: list[dict[str, Any]] | None = None,
    build_fts: bool = False,
    build_vectors: bool = True,
    heartbeat_fn: Any | None = None,
) -> dict[str, Any]:
    """Index paragraphs/chunks using LlamaIndex VectorStoreIndex."""
    _require_llama_index()

    from llama_index.core import VectorStoreIndex  # type: ignore
    from llama_index.core.schema import TextNode  # type: ignore

    from plugin.embeddings.embeddings_cache import CorpusMeta
    from plugin.embeddings.venv.embeddings_sqlite import (
        connect_corpus_db,
        delete_by_chunk_locator,
        delete_paragraph_keys,
        ensure_schema,
    )

    conn = connect_corpus_db(db_path)
    try:
        meta = CorpusMeta.load(meta_path)
        dim = meta.dim if (meta.is_valid and meta.dim > 0) else None
        ensure_schema(conn, dim=dim, with_fts=build_fts, with_vec=build_vectors and dim is not None, model=model_name)

        if delete_keys:
            delete_paragraph_keys(conn, delete_keys, with_fts=build_fts, with_vec=build_vectors)

        for row in rows:
            text = str(row.get("text") or "").strip()
            # Insert stores missing char_end as len(text); delete must use the same locator.
            delete_by_chunk_locator(
                conn,
                str(row.get("doc_url") or ""),
                int(row.get("para_index") or 0),
                int(row.get("char_start") or 0),
                int(row.get("char_end") or len(text)),
                with_fts=build_fts,
                with_vec=build_vectors and dim is not None,
            )
        conn.commit()
    finally:
        conn.close()

    if not rows:
        written_dim = _write_meta(db_path, meta_path, model_name)
        return {"indexed": 0, "dim": written_dim, "storage_backend": "llama_index"}

    nodes = []
    for row in rows:
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        node = TextNode(
            text=text,
            metadata={
                "doc_url": str(row.get("doc_url") or ""),
                "para_index": int(row.get("para_index") or 0),
                "char_start": int(row.get("char_start") or 0),
                "char_end": int(row.get("char_end") or len(text)),
                "content_hash": str(row.get("content_hash") or ""),
                "file_mtime": float(row.get("file_mtime") or 0.0),
            },
        )
        nodes.append(node)

    from plugin.framework.constants import EMBEDDINGS_INGEST_BATCH_SIZE

    vector_store = WriterAgentVectorStore(
        db_path=db_path,
        embedding_model=model_name,
        build_fts=build_fts,
        build_vectors=build_vectors,
    )
    embed_model = WriterAgentEmbedding(
        model_name=model_name,
        embed_batch_size=EMBEDDINGS_INGEST_BATCH_SIZE,
    )

    index = VectorStoreIndex.from_vector_store(vector_store, embed_model=embed_model)

    for i in range(0, len(nodes), EMBEDDINGS_INGEST_BATCH_SIZE):
        chunk = nodes[i : i + EMBEDDINGS_INGEST_BATCH_SIZE]
        index.insert_nodes(chunk)
        if heartbeat_fn:
            heartbeat_fn({"phase": "embed", "progress": min(i + EMBEDDINGS_INGEST_BATCH_SIZE, len(nodes)), "total": len(nodes)})

    written_dim = _write_meta(db_path, meta_path, model_name)

    return {"indexed": len(nodes), "dim": written_dim, "storage_backend": "llama_index"}


def llama_index_knn_search(
    db_path: str,
    query_text: str,
    k: int,
    *,
    model_name: str,
    doc_url_filter: str | None = None,
    use_mmr: bool = True,
    rerank_model: str | None = None,
) -> dict[str, Any]:
    """Semantic search: over-retrieve from VectorStoreIndex, then cross-encoder rerank."""
    _require_llama_index()

    query = str(query_text or "").strip()
    if not query:
        return {"hits": []}

    final_k, fetch_k = hybrid_retrieval_pool(k)
    retriever = _vector_retriever(db_path, model_name, fetch_k, doc_url_filter, build_fts=False)
    nodes = retriever.retrieve(query)
    from plugin.embeddings.venv.embeddings_parent_hits import expand_nodes_to_parent_paragraphs

    nodes = expand_nodes_to_parent_paragraphs(db_path, nodes)
    nodes = _apply_llama_index_postprocessors(
        nodes,
        query,
        final_k=final_k,
        use_rerank=use_mmr,
        rerank_model=resolve_rerank_model(rerank_model),
    )
    return {"hits": _nodes_to_tool_hits(nodes)}


def llama_index_hybrid_search(
    db_path: str,
    query_text: str,
    k: int,
    *,
    model_name: str,
    near_slop: int = DEFAULT_NEAR_SLOP,
    doc_url_filter: str | None = None,
    use_mmr: bool = True,
    rerank_model: str | None = None,
) -> dict[str, Any]:
    """Hybrid FTS + vector: QueryFusionRetriever RRF, then cross-encoder rerank when use_mmr."""
    hits = run_hybrid_retrieval_pipeline(
        db_path,
        query_text,
        k,
        model_name=model_name,
        near_slop=near_slop,
        doc_url_filter=doc_url_filter,
        use_mmr=use_mmr,
        rerank_model=rerank_model,
    )
    return {"hits": hits}


__all__ = [
    "llama_index_installed",
    "build_writer_agent_hybrid_retriever",
    "llama_index_hybrid_search",
    "llama_index_ingest",
    "llama_index_knn_search",
    "run_hybrid_retrieval_pipeline",
]
