# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted venv backend for LanceDB as a side-by-side store.

Selected via Settings → Embeddings → Cross-file search = "LanceDB (experimental)".
Requires the user to have `pip install lancedb` in their Python venv.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from plugin.embeddings.venv.heartbeat_throttle import HeartbeatThrottle

log = logging.getLogger(__name__)

try:
    import lancedb as _lancedb  # type: ignore[import-not-found]
    import pyarrow as _pa  # type: ignore[import-not-found]

    HAS_LANCEDB = True
except Exception:
    _lancedb = None  # type: ignore[assignment]
    _pa = None  # type: ignore[assignment]
    HAS_LANCEDB = False

lancedb = _lancedb  # type: ignore[assignment]
pa = _pa  # type: ignore[assignment]


def _embed_texts(model_name: str, texts: list[str], *, normalize: bool = True) -> list[list[float]]:
    from plugin.embeddings.venv.embeddings_index import embed_texts as _et

    out = _et(model_name, texts, normalize=normalize)
    return out.get("vectors") or []


_TABLE_NAME = "wa_folder_corpus"


def _stable_doc_id(row: dict[str, Any]) -> str:
    """Stable unique id for a paragraph chunk."""
    # Offsets keep identical sub-chunks of one paragraph apart; content_hash covers only the text.
    doc_url = str(row.get("doc_url") or "")
    para = row.get("para_index")
    cs = int(row.get("char_start") or 0)
    ce = int(row.get("char_end") or 0)
    ch = str(row.get("content_hash") or "")[:16]
    return f"{doc_url}#{para}#{cs}#{ce}#{ch}"


def _get_or_create_table(db_path: str, dim: int) -> Any:
    """Open existing LanceDB table or create it with schema."""
    if not HAS_LANCEDB or lancedb is None or pa is None:
        raise RuntimeError("lancedb is not installed in the configured Python venv. Install with: pip install lancedb")

    db = lancedb.connect(db_path)  # type: ignore[attr-defined]
    table_name = _TABLE_NAME

    schema = pa.schema([pa.field("id", pa.string()), pa.field("doc_url", pa.string()), pa.field("body", pa.string()), pa.field("para_index", pa.int32()), pa.field("content_hash", pa.string()), pa.field("file_mtime", pa.float64()), pa.field("vector", pa.list_(pa.float32(), int(dim)))])

    try:
        tbl = db.open_table(table_name)
    except Exception:
        # Create fresh table
        tbl = db.create_table(table_name, schema=schema)
        return tbl

    # Check if schema dimensions match. If not, recreate.
    try:
        tbl_dim = tbl.schema.field("vector").type.list_size
        if tbl_dim != int(dim):
            log.info("LanceDB table dimension mismatch (%d vs %d), recreating table", tbl_dim, dim)
            tbl = db.create_table(table_name, schema=schema, mode="overwrite")
    except Exception as e:
        log.warning("Could not read LanceDB table dimension: %s", e)

    return tbl


def _open_for_search(db_path: str) -> Any:
    if not HAS_LANCEDB or lancedb is None:
        raise RuntimeError("lancedb is not installed in the configured Python venv.")
    db = lancedb.connect(db_path)  # type: ignore[attr-defined]
    return db.open_table(_TABLE_NAME)


def lancedb_ingest_rows(db_path: str, meta_path: str, model_name: str, rows: list[dict[str, Any]], *, build_fts: bool = True, build_vectors: bool = True, heartbeat_fn: Any | None = None) -> dict[str, Any]:
    """Ingest paragraph rows into a LanceDB table."""
    if not rows:
        return {"indexed": 0, "upserted": 0, "dim": 0, "storage_backend": "lancedb"}

    if build_vectors and not (model_name or "").strip():
        raise ValueError("embedding model name is required for LanceDB ingestion")

    bodies = [str(r.get("text") or r.get("body") or "") for r in rows]
    vectors: list[list[float]] = []
    dim = 0
    if build_vectors:
        from plugin.framework.constants import EMBEDDINGS_INGEST_BATCH_SIZE

        for i in range(0, len(bodies), EMBEDDINGS_INGEST_BATCH_SIZE):
            chunk_bodies = bodies[i : i + EMBEDDINGS_INGEST_BATCH_SIZE]
            v = _embed_texts(model_name, chunk_bodies, normalize=True)
            vectors.extend(v)
            if heartbeat_fn:
                heartbeat_fn({"phase": "embed", "progress": len(vectors), "total": len(bodies)})

        if vectors:
            dim = len(vectors[0])

    tbl = _get_or_create_table(db_path, dim or (len(vectors[0]) if vectors else 384))

    # Construct the list of dicts to add/upsert
    data_list = []
    for idx, r in enumerate(rows):
        data_list.append(
            {"id": _stable_doc_id(r), "doc_url": str(r.get("doc_url") or ""), "body": bodies[idx], "para_index": int(r.get("para_index") or 0), "content_hash": str(r.get("content_hash") or ""), "file_mtime": float(r.get("file_mtime") or 0.0), "vector": vectors[idx] if vectors else [0.0] * dim}
        )

    # Perform upsert
    try:
        tbl.upsert(data_list, on="id")
    except Exception:
        # Fallback to delete and add
        ids = [item["id"] for item in data_list]
        if ids:
            try:
                filter_expr = "id in (" + ", ".join(f"'{id_}'" for id_ in ids) + ")"
                tbl.delete(filter_expr)
            except Exception:
                pass
        tbl.add(data_list)

    if build_fts:
        try:
            tbl.create_fts_index("body", replace=True)
        except Exception as e:
            log.warning("Failed to create/replace FTS index on body: %s", e)

    count = len(tbl)

    # Write/refresh the shared corpus_meta.json
    from plugin.embeddings.embeddings_cache import SCHEMA_VERSION, CorpusMeta

    meta_p = Path(str(meta_path))
    CorpusMeta.load(meta_p).update(
        schema_version=SCHEMA_VERSION,
        embedding_model=model_name,
        dim=dim or 0,
        chunk_count=count,
        storage_backend="lancedb",
        updated_at=str(time.time()),
    ).save(meta_p)

    return {"indexed": len(rows), "upserted": len(rows), "dim": dim, "storage_backend": "lancedb"}


def _shape_hit(d: dict[str, Any]) -> dict[str, Any]:
    """Map a LanceDB dictionary row to the expected hit contract."""
    # LanceDB returns score as '_distance' for vector search, or '_score' for FTS/hybrid.
    score_raw = d.get("_score") or d.get("_distance") or 0.0
    try:
        score = float(score_raw)
    except (TypeError, ValueError):
        score = 0.0

    # If it was vector search, score is distance; convert to similarity score.
    if "_distance" in d and "_score" not in d:
        score = max(0.0, 1.0 - score)

    return {"doc_url": str(d.get("doc_url") or ""), "score": score, "snippet": str(d.get("body") or "").strip(), "para_index": int(d.get("para_index") or 0) if d.get("para_index") is not None else None, "content_hash": str(d.get("content_hash") or "")}


def lancedb_knn_search(db_path: str, query_text: str, k: int, *, model_name: str, doc_url_filter: str | None = None, use_mmr: bool = True, rerank_model: str | None = None) -> dict[str, Any]:
    """Semantic vector search."""
    if not HAS_LANCEDB:
        return {"hits": [], "error": "lancedb not available in venv", "backend": "lancedb"}
    tbl = _open_for_search(db_path)
    qvec = _embed_texts(model_name, [query_text], normalize=True)
    if not qvec:
        return {"hits": [], "backend": "lancedb"}

    qb = tbl.search(qvec[0]).limit(int(k or 5))
    if doc_url_filter:
        qb = qb.where(f"doc_url = '{doc_url_filter}'")

    docs = qb.to_list()
    hits = [_shape_hit(d) for d in docs]
    return {"hits": hits, "backend": "lancedb"}


def lancedb_hybrid_search(db_path: str, query_text: str, k: int, *, model_name: str, near_slop: int = 10, doc_url_filter: str | None = None, use_mmr: bool = True, rerank_model: str | None = None) -> dict[str, Any]:
    """Hybrid FTS + vector search."""
    if not HAS_LANCEDB:
        return {"hits": [], "error": "lancedb not available in venv", "backend": "lancedb"}
    tbl = _open_for_search(db_path)

    # Note: LanceDB hybrid search requires schema with embeddings or query_type="hybrid".
    qb = tbl.search(query_text, query_type="hybrid").limit(int(k or 10))
    if doc_url_filter:
        qb = qb.where(f"doc_url = '{doc_url_filter}'")

    try:
        docs = qb.to_list()
    except Exception as exc:
        # Fall back to vector search if hybrid/FTS index is not ready or fails
        log.warning("LanceDB hybrid search failed, falling back to KNN: %s", exc)
        qvec = _embed_texts(model_name, [query_text], normalize=True)
        if not qvec:
            return {"hits": [], "backend": "lancedb"}
        qb = tbl.search(qvec[0]).limit(int(k or 10))
        if doc_url_filter:
            qb = qb.where(f"doc_url = '{doc_url_filter}'")
        docs = qb.to_list()

    hits = [_shape_hit(d) for d in docs]
    return {"hits": hits, "backend": "lancedb"}


def maintain_folder_lancedb(listing_root: str, embedding_model: str, *, mode: str = "auto", heartbeat_fn: Callable[[dict[str, Any]], None] | None = None, hb: HeartbeatThrottle | None = None) -> dict[str, Any]:
    """LanceDB specific folder maintain."""

    from plugin.embeddings.embeddings_cache import SCHEMA_VERSION, CorpusMeta, lancedb_collection_path
    from plugin.embeddings.embeddings_fs import guess_indexable_paths, indexable_chunks_from_path

    root = str(listing_root or "").strip()
    if not root:
        raise ValueError("listing_root is required")

    meta_path = Path(root) / "writeragent_embeddings" / "corpus_meta.json"

    # Do not return early when meta chunk_count > 0. That skipped the
    # incremental mtime loop, which skips unchanged files and picks up new
    # or modified ones. row_count > 0 is not "nothing to do".

    if not HAS_LANCEDB or lancedb is None:
        raise RuntimeError("LanceDB backend selected but the 'lancedb' package is not importable in the configured Python venv.")

    coll_path = str(lancedb_collection_path(root, create_parent=True))

    _hb = hb or HeartbeatThrottle(heartbeat_fn)

    files = guess_indexable_paths(root)
    total = len(files)
    indexed = 0
    upserted_total = 0
    failed_files: list[str] = []

    _hb.emit({"phase": "start", "mode": mode, "listing_root": root, "files": total}, immediate=True)

    # Probe dim
    dim = 0
    for f in files:
        try:
            _unused, chunks = indexable_chunks_from_path(f.path, doc_url=f.url, file_mtime=f.modified)
            if chunks:
                sample = str(getattr(chunks[0], "text", "") or "")
                if sample:
                    v = _embed_texts(embedding_model, [sample], normalize=True)
                    if v and v[0]:
                        dim = len(v[0])
                    break
        except Exception:
            continue
    init_meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "embedding_model": embedding_model,
        "storage_backend": "lancedb",
    }
    if dim > 0:
        init_meta["dim"] = dim
    CorpusMeta.load(meta_path).update(**init_meta).save(meta_path)

    # Purge deleted files and track indexed files in corpus.db.
    current_urls = {entry.url for entry in files}
    db_path = str(Path(root) / "writeragent_embeddings" / "corpus.db")
    from plugin.embeddings.venv.embeddings_sqlite import (
        connect_corpus_db,
        ensure_schema,
        file_mtime_is_stale,
        get_all_indexed_urls_in_db,
        mark_file_indexed_in_db,
        remove_file_from_index_in_db,
    )

    conn = connect_corpus_db(db_path)
    try:
        ensure_schema(conn, with_fts=False, with_vec=False)
        indexed_urls = set(get_all_indexed_urls_in_db(conn))

        table_dir = Path(coll_path) / f"{_TABLE_NAME}.lance"
        tbl = None
        purge_open_failed = False
        try:
            tbl = _open_for_search(coll_path)
        except Exception as e:
            if table_dir.exists():
                log.warning("lancedb open failed for stale purge: %s", e)
                purge_open_failed = True

        if not purge_open_failed:
            for url in indexed_urls:
                if url in current_urls:
                    continue
                if tbl is not None:
                    try:
                        tbl.delete(f"doc_url = '{url}'")
                    except Exception as e:
                        log.warning("lancedb delete failed for stale %s: %s", url, e)
                        continue
                remove_file_from_index_in_db(conn, url)

        for idx, entry in enumerate(files):
            _hb.emit({"phase": "extract", "file": entry.name, "index": idx, "total": total, "mode": mode}, immediate=True)

            try:
                tbl = _open_for_search(coll_path)
                file_docs = tbl.search().where(f"doc_url = '{entry.url}'").limit(1).to_list()
                if file_docs:
                    mtime = file_docs[0].get("file_mtime")
                    if mtime is not None and not file_mtime_is_stale(mtime, entry.modified):
                        if entry.url not in indexed_urls:
                            mark_file_indexed_in_db(conn, entry.url, entry.modified, indexed_at=time.time())
                            indexed_urls.add(entry.url)
                        continue
            except Exception as e:
                # Log a probe failure. Swallowing it falls through to a full re-embed.
                log.warning("lancedb incremental probe failed for %s: %s", entry.name, e)

            try:
                paragraph_count, chunks = indexable_chunks_from_path(entry.path, doc_url=entry.url, file_mtime=entry.modified)
            except Exception as e:
                log.debug("lancedb extract failed for %s: %s", entry.name, e)
                continue

            if chunks is None:
                # Failed extract is not an empty document. Do not purge stored rows.
                continue

            rows = [{"doc_url": c.doc_url, "para_index": c.para_index, "char_start": c.char_start, "char_end": c.char_end, "content_hash": c.content_hash, "text": c.text, "file_mtime": c.file_mtime} for c in chunks]

            _hb.emit({"phase": "extract", "file": entry.name, "paragraphs": paragraph_count, "chunks": len(rows), "mode": "lancedb"}, immediate=True)

            if rows:
                # Probe outside the per-file guard so a broken embedder stops before
                # deleting this file's existing rows and stripping the rest of the index.
                _embed_texts(embedding_model, ["probe"])

            # For clean per-file refresh, delete previous docs for this doc_url.
            tbl = None
            try:
                tbl = _open_for_search(coll_path)
            except Exception as e:
                if table_dir.exists():
                    # Existing table could not be opened; skipping avoids duplicating stale rows.
                    log.warning("lancedb open failed for %s: %s", entry.name, e)
                    failed_files.append(entry.name)
                    continue
            if tbl is not None:
                try:
                    tbl.delete(f"doc_url = '{entry.url}'")
                except Exception as e:
                    # Failed delete leaves stale/duplicate chunks if re-ingested.
                    # Skip re-ingest and marking for this file so the next run can retry.
                    log.warning("lancedb delete failed for %s: %s", entry.name, e)
                    failed_files.append(entry.name)
                    continue

            if not rows:
                mark_file_indexed_in_db(conn, entry.url, entry.modified, indexed_at=time.time())
                continue

            try:
                res = lancedb_ingest_rows(coll_path, str(meta_path), embedding_model, rows, build_fts=True, build_vectors=True)
            except ImportError:
                # A missing package breaks every file.
                raise
            except Exception:
                log.exception("lancedb ingest failed for %s", entry.name)
                failed_files.append(entry.name)
                # No row with the new mtime was stored, so the mtime check will retry this file on the next run.
                continue
            mark_file_indexed_in_db(conn, entry.url, entry.modified, indexed_at=time.time())
            res_dim = int(res.get("dim") or 0)
            if res_dim > 0:
                dim = res_dim
            up = int(res.get("upserted") or res.get("indexed") or 0)
            upserted_total += up
            indexed += len(rows)

            _hb.emit({"phase": "index", "file": entry.name, "paragraphs": paragraph_count, "chunks": up, "upserted": up, "mode": "lancedb"}, immediate=True)
    finally:
        conn.close()

    final_count: int | None = None
    try:
        tbl = _open_for_search(coll_path)
        final_count = len(tbl)
    except Exception as e:
        log.warning("lancedb open failed for final count: %s", e)

    meta = CorpusMeta.load(meta_path)
    final_meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "embedding_model": embedding_model,
        "storage_backend": "lancedb",
        "updated_at": str(time.time()),
    }
    if dim > 0:
        final_meta["dim"] = dim
    if final_count is not None:
        final_meta["chunk_count"] = final_count
    meta.update(**final_meta).save(meta_path)
    row_count = final_count if final_count is not None else meta.chunk_count

    _hb.emit({"phase": "done", "mode": mode, "indexed_paragraphs": indexed, "upserted": upserted_total}, immediate=True)

    return {"mode": "lancedb", "indexed_paragraphs": indexed, "files": total, "upserted": upserted_total, "row_count": row_count, "storage_backend": "lancedb", "failed_files": failed_files}
