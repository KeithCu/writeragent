# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.embeddings.venv.embeddings_llama_index."""
from __future__ import annotations

import copy
import importlib.util
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.embeddings.embeddings_cache import CorpusMeta
from plugin.embeddings.venv import embeddings_llama_index
from plugin.embeddings.venv.embeddings_llama_index import llama_index_installed
from plugin.embeddings.venv.embeddings_sqlite import (
    connect_corpus_db,
    corpus_chunk_count,
    ensure_schema,
    upsert_chunk_with_vector,
)


def test_nodes_to_tool_hits_preserves_matched_by():
    node = SimpleNamespace(
        node_id="42",
        text="hello world",
        metadata={
            "doc_url": "file:///doc.odt",
            "para_index": 3,
            "matched_by": ["fts", "vec"],
        },
    )
    scored = SimpleNamespace(node=node, score=0.05)
    hits = embeddings_llama_index._nodes_to_tool_hits([scored])
    assert len(hits) == 1
    assert hits[0]["chunk_id"] == 42
    assert hits[0]["doc_url"] == "file:///doc.odt"
    assert hits[0]["para_index"] == 3
    assert hits[0]["matched_by"] == ["fts", "vec"]


def test_nodes_to_tool_hits_skips_snippet_truncation_for_parent_expanded():
    long_text = "word " * 200
    node = SimpleNamespace(
        node_id="1",
        text=long_text,
        metadata={
            "doc_url": "file:///doc.odt",
            "para_index": 0,
            "parent_expanded": True,
        },
    )
    scored = SimpleNamespace(node=node, score=0.5)
    hits = embeddings_llama_index._nodes_to_tool_hits([scored])
    assert hits[0]["snippet"] == long_text.strip()


def test_apply_postprocessors_truncates_without_rerank():
    nodes = [SimpleNamespace(node=SimpleNamespace(text=f"n{i}", metadata={}), score=1.0) for i in range(5)]
    out = embeddings_llama_index._apply_llama_index_postprocessors(
        nodes,
        SimpleNamespace(query_str="q"),
        final_k=2,
        use_rerank=False,
    )
    assert len(out) == 2


@pytest.mark.skipif(
    not llama_index_installed(),
    reason="llama-index-core is not installed in the testing environment",
)
def test_writer_agent_embedding_delegates_to_embed_texts():
    mock_vectors = [[0.1, 0.2, 0.3]]
    with patch(
        "plugin.embeddings.venv.embeddings_index.embed_texts",
        return_value={"vectors": mock_vectors},
    ) as mock_embed:
        embed_model = embeddings_llama_index.WriterAgentEmbedding(model_name="mock-model")

        result_query = embed_model._get_query_embedding("hello")
        assert result_query == [0.1, 0.2, 0.3]
        mock_embed.assert_any_call("mock-model", ["hello"])

        result_text = embed_model._get_text_embedding("world")
        assert result_text == [0.1, 0.2, 0.3]
        mock_embed.assert_any_call("mock-model", ["world"])


@pytest.mark.skipif(
    not llama_index_installed(),
    reason="llama-index-core is not installed in the testing environment",
)
def test_writer_agent_fts_retriever_converts_inverted_score():
    mock_hits = [
        {"chunk_id": 1, "doc_url": "file:///doc.odt", "para_index": 0, "snippet": "hello world", "score": -5.2}
    ]
    with patch("plugin.embeddings.venv.embeddings_sqlite.fts_corpus_search", return_value=mock_hits):
        retriever = embeddings_llama_index.WriterAgentFTSRetriever(db_path="/tmp/fake.db", near_slop=10)
        from llama_index.core import QueryBundle

        nodes = retriever._retrieve(QueryBundle("hello"))
        assert len(nodes) == 1
        assert nodes[0].node.text == "hello world"
        assert nodes[0].node.node_id == "1"
        assert nodes[0].node.metadata["doc_url"] == "file:///doc.odt"
        assert nodes[0].node.metadata["para_index"] == 0
        assert nodes[0].node.metadata["matched_by"] == ["fts"]
        assert nodes[0].score == 5.2


@pytest.mark.skipif(
    not llama_index_installed(),
    reason="llama-index-core is not installed in the testing environment",
)
def test_writer_agent_vector_store_delete_delegates_to_sqlite():
    mock_rows = [{"chunk_id": 42}]
    mock_conn = MagicMock()
    mock_conn.execute.return_value.fetchall.return_value = mock_rows

    with patch("plugin.embeddings.venv.embeddings_sqlite.connect_corpus_db", return_value=mock_conn), patch(
        "plugin.embeddings.venv.embeddings_sqlite.delete_chunk_ids"
    ) as mock_delete:
        store = embeddings_llama_index.WriterAgentVectorStore(
            db_path="/tmp/fake.db",
            embedding_model="mock-model",
            build_fts=True,
            build_vectors=True,
        )
        store.delete(ref_doc_id="file:///doc.odt")

        mock_conn.execute.assert_called_with("SELECT chunk_id FROM chunks WHERE doc_url = ?", ("file:///doc.odt",))
        mock_delete.assert_called_with(mock_conn, [42], with_fts=True, with_vec=True)
        mock_conn.commit.assert_called_once()


@pytest.mark.skipif(
    not llama_index_installed(),
    reason="llama-index-core is not installed in the testing environment",
)
def test_build_hybrid_retriever_without_openai_api_key(monkeypatch):
    """QueryFusionRetriever must not require OPENAI_API_KEY when num_queries=1."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    mock_vector = MagicMock()
    mock_fts = MagicMock()
    with patch(
        "plugin.embeddings.venv.embeddings_llama_index.WriterAgentVectorStore",
    ), patch(
        "plugin.embeddings.venv.embeddings_llama_index.WriterAgentEmbedding",
    ), patch(
        "plugin.embeddings.venv.embeddings_llama_index.VectorStoreIndex.from_vector_store",
        return_value=MagicMock(as_retriever=MagicMock(return_value=mock_vector)),
    ), patch(
        "plugin.embeddings.venv.embeddings_llama_index.WriterAgentFTSRetriever",
        return_value=mock_fts,
    ), patch(
        "plugin.embeddings.venv.embeddings_llama_index.QueryFusionRetriever",
    ) as mock_qfr:
        embeddings_llama_index.build_writer_agent_hybrid_retriever(
            "/tmp/corpus.db",
            "mock-model",
            fetch_k=20,
        )
        assert mock_qfr.call_args.kwargs.get("llm") is not None
        assert mock_qfr.call_args.kwargs.get("num_queries") == 1


@pytest.mark.skipif(
    not llama_index_installed(),
    reason="llama-index-core is not installed in the testing environment",
)
def test_run_hybrid_retrieval_pipeline_uses_rerank_postprocessor():
    mock_node = embeddings_llama_index.NodeWithScore(
        node=embeddings_llama_index.TextNode(
            text="snippet text",
            id_="9",
            metadata={"doc_url": "file:///hit.odt", "para_index": 1},
        ),
        score=0.03,
    )
    mock_retriever = MagicMock()
    mock_retriever.retrieve.return_value = [mock_node]

    def _fake_rerank(_query, candidates, *, model, top_n):
        del model, top_n
        return candidates

    with patch(
        "plugin.embeddings.venv.embeddings_llama_index.build_writer_agent_hybrid_retriever",
        return_value=mock_retriever,
    ), patch(
        "plugin.embeddings.venv.embeddings_parent_hits.expand_nodes_to_parent_paragraphs",
        side_effect=lambda _db, nodes: nodes,
    ), patch(
        "plugin.embeddings.venv.embeddings_cross_encoder_rerank.cross_encoder_rerank_candidates",
        side_effect=_fake_rerank,
    ) as mock_rerank:
        hits = embeddings_llama_index.run_hybrid_retrieval_pipeline(
            "/tmp/corpus.db",
            "query",
            5,
            model_name="mock-model",
            use_mmr=True,
        )
    assert len(hits) == 1
    assert hits[0]["doc_url"] == "file:///hit.odt"
    mock_rerank.assert_called_once()


@patch("plugin.embeddings.venv.embeddings_cross_encoder_rerank.cross_encoder_rerank_candidates")
def test_llama_index_postprocessor_uses_shared_cross_encoder(mock_rerank: MagicMock) -> None:
    if not llama_index_installed():
        pytest.skip("llama-index-core not installed")

    from llama_index.core.schema import NodeWithScore, TextNode  # type: ignore
    from llama_index.core import QueryBundle  # type: ignore

    node = TextNode(text="snippet one", id_="1", metadata={"doc_url": "file:///a.odt", "para_index": 0})
    nodes = [NodeWithScore(node=node, score=0.5)]
    mock_rerank.return_value = [{"snippet": "snippet one", "score": 0.9, "chunk_id": "1", "doc_url": "file:///a.odt", "para_index": 0}]

    out = embeddings_llama_index._apply_llama_index_postprocessors(
        nodes,
        QueryBundle(query_str="query"),
        final_k=3,
        use_rerank=True,
        rerank_model="cross-encoder/ms-marco-MiniLM-L-6-v2",
    )

    mock_rerank.assert_called_once()
    assert len(out) == 1
    assert out[0].score == pytest.approx(0.9)


@pytest.mark.skipif(
    not llama_index_installed(),
    reason="llama-index-core is not installed in the testing environment",
)
def test_llama_index_ingest_passes_model_to_ensure_schema(tmp_path):
    meta_path = tmp_path / "corpus_meta.json"
    meta_path.write_text('{"dim": "4", "embedding_model": "custom-model"}', encoding="utf-8")
    db_path = tmp_path / "corpus.db"
    mock_conn = MagicMock()

    with (
        patch("plugin.embeddings.venv.embeddings_sqlite.connect_corpus_db", return_value=mock_conn),
        patch("plugin.embeddings.venv.embeddings_sqlite.ensure_schema") as mock_schema,
        patch.object(embeddings_llama_index, "_write_meta"),
    ):
        embeddings_llama_index.llama_index_ingest(
            str(db_path),
            str(meta_path),
            "custom-model",
            [],
            build_fts=True,
            build_vectors=True,
        )

    assert mock_schema.call_args.kwargs["model"] == "custom-model"


@contextmanager
def _llama_index_adapters() -> Iterator[types.ModuleType]:
    """Yield a private copy of embeddings_llama_index with adapter classes defined.

    Host pytest often lacks llama-index-core, so the production module skips
    class definitions at import. Stub the LlamaIndex bases, load a second copy
    under a private name, then restore the stubs. The shared module is left alone.
    """
    if llama_index_installed():
        yield embeddings_llama_index
        return

    class BaseRetriever:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

    class BaseEmbedding:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

    class BasePydanticVectorStore:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

    class TextNode:
        def __init__(self, text: str = "", id_: str | None = None, metadata: dict | None = None, **kwargs: object) -> None:
            del kwargs
            self.text = text
            self.node_id = id_ or ""
            self.metadata = metadata or {}
            self.embedding = None

    class NodeWithScore:
        def __init__(self, node: object, score: float | None = None) -> None:
            self.node = node
            self.score = score

    stub_names = (
        "llama_index",
        "llama_index.core",
        "llama_index.core.schema",
        "llama_index.core.base",
        "llama_index.core.base.base_retriever",
        "llama_index.core.embeddings",
        "llama_index.core.vector_stores",
        "llama_index.core.vector_stores.types",
    )
    saved = {name: sys.modules.get(name) for name in stub_names}

    class VectorStoreIndex:
        pass

    core = types.ModuleType("llama_index.core")
    core.VectorStoreIndex = VectorStoreIndex  # type: ignore[attr-defined]
    schema = types.ModuleType("llama_index.core.schema")
    schema.TextNode = TextNode  # type: ignore[attr-defined]
    schema.NodeWithScore = NodeWithScore  # type: ignore[attr-defined]
    retriever_mod = types.ModuleType("llama_index.core.base.base_retriever")
    retriever_mod.BaseRetriever = BaseRetriever  # type: ignore[attr-defined]
    embeddings_mod = types.ModuleType("llama_index.core.embeddings")
    embeddings_mod.BaseEmbedding = BaseEmbedding  # type: ignore[attr-defined]
    stores_mod = types.ModuleType("llama_index.core.vector_stores.types")
    stores_mod.BasePydanticVectorStore = BasePydanticVectorStore  # type: ignore[attr-defined]
    stores_mod.VectorStoreQuery = object  # type: ignore[attr-defined]
    stores_mod.VectorStoreQueryResult = object  # type: ignore[attr-defined]
    sys.modules["llama_index"] = types.ModuleType("llama_index")
    sys.modules["llama_index.core"] = core
    sys.modules["llama_index.core.schema"] = schema
    sys.modules["llama_index.core.base"] = types.ModuleType("llama_index.core.base")
    sys.modules["llama_index.core.base.base_retriever"] = retriever_mod
    sys.modules["llama_index.core.embeddings"] = embeddings_mod
    sys.modules["llama_index.core.vector_stores"] = types.ModuleType("llama_index.core.vector_stores")
    sys.modules["llama_index.core.vector_stores.types"] = stores_mod
    copy_name = "embeddings_llama_index_stub_copy"
    try:
        spec = importlib.util.spec_from_file_location(copy_name, embeddings_llama_index.__file__)
        assert spec is not None and spec.loader is not None
        copy_mod = importlib.util.module_from_spec(spec)
        sys.modules[copy_name] = copy_mod
        spec.loader.exec_module(copy_mod)
        yield copy_mod
    finally:
        sys.modules.pop(copy_name, None)
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def test_hybrid_retriever_passes_doc_url_filter_to_fts():
    captured: dict[str, object] = {}

    class _CaptureFTS:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args
            captured.update(kwargs)

    fusion_modes = SimpleNamespace(RECIPROCAL_RANK="rrf")
    retrievers_mod = types.ModuleType("llama_index.core.retrievers")
    retrievers_mod.QueryFusionRetriever = MagicMock()  # type: ignore[attr-defined]
    fusion_mod = types.ModuleType("llama_index.core.retrievers.fusion_retriever")
    fusion_mod.FUSION_MODES = fusion_modes  # type: ignore[attr-defined]
    mock_llm_mod = types.ModuleType("llama_index.core.llms.mock")
    mock_llm_mod.MockLLM = MagicMock  # type: ignore[attr-defined]
    llms_mod = types.ModuleType("llama_index.core.llms")

    with _llama_index_adapters() as li, patch.object(li, "_vector_retriever", return_value=MagicMock()), patch.object(
        li, "WriterAgentFTSRetriever", side_effect=_CaptureFTS
    ), patch.dict(
        sys.modules,
        {
            "llama_index.core.retrievers": retrievers_mod,
            "llama_index.core.retrievers.fusion_retriever": fusion_mod,
            "llama_index.core.llms": llms_mod,
            "llama_index.core.llms.mock": mock_llm_mod,
        },
    ):
        li.build_writer_agent_hybrid_retriever(
            "/tmp/corpus.db",
            "mock-model",
            fetch_k=20,
            doc_url_filter="file:///target.odt",
        )
    assert captured["doc_url_filter"] == "file:///target.odt"


def test_fts_retriever_passes_doc_url_filter_to_search():
    mock_hits = [
        {"chunk_id": 1, "doc_url": "file:///target.odt", "para_index": 0, "snippet": "hello", "score": -1.0}
    ]
    with _llama_index_adapters() as li, patch(
        "plugin.embeddings.venv.embeddings_sqlite.connect_corpus_db", return_value=MagicMock()
    ), patch(
        "plugin.embeddings.venv.embeddings_sqlite.fts_corpus_search",
        return_value=mock_hits,
    ) as mock_fts:
        retriever = li.WriterAgentFTSRetriever(
            db_path="/tmp/fake.db",
            near_slop=10,
            doc_url_filter="file:///target.odt",
        )
        retriever._retrieve(SimpleNamespace(query_str="hello"))
    assert mock_fts.call_args.kwargs["doc_url_filter"] == "file:///target.odt"


def test_vector_store_add_empty_nodes_does_not_require_dim(tmp_path):
    db_path = tmp_path / "corpus.db"
    with _llama_index_adapters() as li:
        store = li.WriterAgentVectorStore(
            db_path=str(db_path),
            embedding_model="mock-model",
            build_fts=True,
            build_vectors=True,
        )
        assert store.add([]) == []


def test_llama_index_ingest_missing_char_end_deletes_full_span(tmp_path):
    pytest.importorskip("sqlite_vec")
    db_path = tmp_path / "corpus.db"
    meta_path = tmp_path / "corpus_meta.json"
    text = "hello world"
    conn = connect_corpus_db(db_path)
    try:
        ensure_schema(conn, dim=4, with_fts=True, with_vec=True, model="mock-model")
        upsert_chunk_with_vector(
            conn,
            {
                "doc_url": "file:///a.odt",
                "para_index": 0,
                "char_start": 0,
                "char_end": len(text),
                "content_hash": "old",
                "text": text,
                "file_mtime": 1.0,
            },
            [1.0, 0.0, 0.0, 0.0],
            model="mock-model",
            with_fts=True,
            with_vec=True,
        )
        conn.commit()
        assert corpus_chunk_count(conn) == 1
    finally:
        conn.close()

    class _NoopStore:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

        def add(self, nodes: list) -> list:
            return []

    fake_index = MagicMock()
    fake_index.insert_nodes = MagicMock()
    with _llama_index_adapters() as li, patch.object(
        li, "WriterAgentVectorStore", _NoopStore
    ), patch.object(li, "WriterAgentEmbedding", MagicMock), patch.dict(
        sys.modules,
        {
            "llama_index.core": types.SimpleNamespace(
                VectorStoreIndex=types.SimpleNamespace(from_vector_store=lambda *a, **k: fake_index)
            ),
            "llama_index.core.schema": types.SimpleNamespace(
                TextNode=lambda text, metadata: SimpleNamespace(text=text, metadata=metadata, embedding=None)
            ),
        },
    ):
        li.llama_index_ingest(
            str(db_path),
            str(meta_path),
            "mock-model",
            [{"doc_url": "file:///a.odt", "para_index": 0, "char_start": 0, "text": text, "content_hash": "new"}],
            build_fts=True,
            build_vectors=True,
        )

    conn = connect_corpus_db(db_path)
    try:
        assert corpus_chunk_count(conn) == 0
    finally:
        conn.close()


def test_llama_index_ingest_delete_only_preserves_stored_dim(tmp_path):
    pytest.importorskip("sqlite_vec")
    db_path = tmp_path / "corpus.db"
    meta_path = tmp_path / "corpus_meta.json"

    def _row(url: str, text: str = "hello") -> dict[str, object]:
        return {
            "doc_url": url,
            "para_index": 0,
            "char_start": 0,
            "char_end": len(text),
            "content_hash": url,
            "text": text,
            "file_mtime": 1.0,
        }

    with _llama_index_adapters() as li:

        class _CopyEmbedIndex:
            def __init__(self, vector_store: object) -> None:
                self._vector_store = vector_store

            def insert_nodes(self, nodes: list) -> None:
                copies = []
                for node in nodes:
                    copied = copy.copy(node)
                    copied.embedding = [1.0, 0.0, 0.0, 0.0]
                    copies.append(copied)
                self._vector_store.add(copies)

        def _from_vector_store(vector_store: object, embed_model: object = None, **kwargs: object) -> _CopyEmbedIndex:
            del embed_model, kwargs
            return _CopyEmbedIndex(vector_store)

        with patch.object(li, "WriterAgentEmbedding", MagicMock), patch.dict(
            sys.modules,
            {
                "llama_index.core": types.SimpleNamespace(
                    VectorStoreIndex=types.SimpleNamespace(from_vector_store=_from_vector_store)
                ),
                "llama_index.core.schema": types.SimpleNamespace(
                    TextNode=lambda text, metadata: SimpleNamespace(
                        text=text, metadata=metadata, embedding=None, node_id=""
                    )
                ),
            },
        ):
            result = li.llama_index_ingest(
                str(db_path),
                str(meta_path),
                "mock-model",
                [_row("file:///a"), _row("file:///b")],
                build_fts=True,
                build_vectors=True,
            )
            assert result["dim"] == 4
            assert CorpusMeta.load(meta_path).dim == 4

            deleted = li.llama_index_ingest(
                str(db_path),
                str(meta_path),
                "mock-model",
                [],
                delete_keys=[{"doc_url": "file:///b", "para_index": 0}],
                build_fts=True,
                build_vectors=True,
            )

    assert deleted["dim"] == 4
    assert CorpusMeta.load(meta_path).dim == 4
