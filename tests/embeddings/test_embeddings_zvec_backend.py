# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Basic tests for the zvec side-by-side backend (plugin.embeddings.venv.embeddings_zvec).

These tests must pass with or without the optional 'zvec' package installed in the
test environment (the project dev venv does not require it; users install it in their
own embeddings venv to select the mode in Settings).

New feature coverage requirement satisfied by the presence of this matching test_ module
plus the exercised paths in the updated embeddings tools/indexer/service when the mode
is "zvec".
"""

from __future__ import annotations

import json
import re

import pytest

from plugin.embeddings.venv import embeddings_zvec as zv
from plugin.embeddings.venv.embeddings_zvec import (
    _COLL_CACHE,
    maintain_folder_zvec,
    zvec_clear_cache,
)


def test_stable_doc_id_shape():
    """_stable_doc_id (internal) produces a non-empty str for a typical row dict."""
    # The helper is not exported in __all__, but is present for the implementation.
    row = {"doc_url": "file:///tmp/Writing/foo.odt", "para_index": 3, "char_start": 10, "char_end": 42, "content_hash": "deadbeef12345678", "text": "hello world", "file_mtime": 1710000000.0}
    doc_id = zv._stable_doc_id(row)  # type: ignore[attr-defined]
    assert isinstance(doc_id, str) and len(doc_id) == 64
    assert re.match(r"^[a-f0-9]{64}$", doc_id) is not None


def test_hit_shape_helper_does_not_crash_on_minimal_doc():
    """_shape_hit must tolerate a minimal object with .field (simulating a zvec Doc result)."""

    class _FakeDoc:
        def __init__(self):
            self.score = 0.91
            self._f = {"doc_url": "file:///tmp/x.odt", "body": "snippet here", "para_index": 2}

        def field(self, k):
            return self._f.get(k)

    h = zv._shape_hit(_FakeDoc())  # type: ignore[attr-defined]
    assert h["doc_url"] == "file:///tmp/x.odt"
    assert "snippet" in h["snippet"]
    assert h["para_index"] == 2
    assert abs(h["score"] - 0.91) < 1e-6


@pytest.mark.skipif(not zv.HAS_ZVEC, reason="zvec not installed")
def test_maintain_zvec_incremental_does_not_clear(tmp_path):
    listing_root = str(tmp_path)
    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir()
    meta_path = meta_dir / "corpus_meta.json"

    with open(meta_path, "w") as m:
        json.dump({"schema_version": "v3", "chunk_count": 5, "embedding_model": "test-model"}, m)

    out = maintain_folder_zvec(listing_root, "test-model", mode="incremental")
    assert out["indexed_paragraphs"] == 0
    assert out["mode"] == "incremental"
    assert out["row_count"] == 5
    assert out["indexed_paragraphs"] == 0


def test_maintain_zvec_cold_proceeds(tmp_path):
    listing_root = str(tmp_path)
    try:
        out = maintain_folder_zvec(listing_root, "test-model", mode="cold")
        assert out["mode"] in ["cold", "zvec"]
    except Exception as e:
        assert "Zvec backend selected but the 'zvec' package is not importable" in str(e)


def test_zvec_clear_cache_invalidates():
    """Verify zvec_clear_cache pops an item from _COLL_CACHE."""
    test_path = "/tmp/fake_collection"
    _COLL_CACHE[test_path] = "fake_collection_obj"

    assert test_path in _COLL_CACHE

    zvec_clear_cache(test_path)

    assert test_path not in _COLL_CACHE


@pytest.mark.parametrize(
    ("stored_delta", "expect_ingest"),
    [
        (-0.5, True),  # file is newer by < 1 s: must re-index
        (0.5, False),  # file is older by < 1 s: within rounding tolerance
        (1.0, True),  # file is older by >= 1 s: must re-index
    ],
)
def test_zvec_maintain_mtime_staleness_rule(tmp_path, stored_delta, expect_ingest):
    """maintain_folder_zvec matches file_is_stale_in_db's asymmetric 1 s tolerance."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 1}),
        encoding="utf-8",
    )
    doc = tmp_path / "note.odt"
    doc.write_text("x", encoding="utf-8")
    current_mtime = 100.0
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=current_mtime, name="note.odt")
    chunk = ParagraphChunk(
        doc_url=entry.url,
        para_index=0,
        char_start=0,
        char_end=5,
        text="hello",
        content_hash="abc",
        file_mtime=current_mtime,
        doc_path=str(doc),
    )

    mock_coll = MagicMock()
    mock_coll.query.return_value = [{"file_mtime": current_mtime + stored_delta}]
    mock_coll.stats = SimpleNamespace(doc_count=1)
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(zv, "zvec_ingest_rows", return_value={"upserted": 1, "indexed": 1}) as mock_ingest,
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    assert (mock_ingest.call_count == 1) is expect_ingest


def test_zvec_maintain_continues_past_ingest_failure(tmp_path):
    """A failing zvec ingest on the first file records it in failed_files and still indexes later files."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 0}),
        encoding="utf-8",
    )
    bad = tmp_path / "bad.odt"
    good = tmp_path / "good.odt"
    bad.write_text("x", encoding="utf-8")
    good.write_text("y", encoding="utf-8")
    entries = [
        WriterFileEntry(path=str(bad), url=bad.as_uri(), modified=10.0, name="bad.odt"),
        WriterFileEntry(path=str(good), url=good.as_uri(), modified=20.0, name="good.odt"),
    ]
    chunks_by_path = {
        str(bad): (1, [ParagraphChunk(doc_url=bad.as_uri(), para_index=0, char_start=0, char_end=3, text="bad", content_hash="h1", file_mtime=10.0, doc_path=str(bad))]),
        str(good): (1, [ParagraphChunk(doc_url=good.as_uri(), para_index=0, char_start=0, char_end=4, text="good", content_hash="h2", file_mtime=20.0, doc_path=str(good))]),
    }
    attempted: list[str] = []

    def fake_ingest(_path, _meta, _model, rows, **_kwargs):
        name = rows[0]["doc_url"].split("/")[-1]
        attempted.append(name)
        if name == "bad.odt":
            raise RuntimeError("ingest boom")
        return {"upserted": 1, "indexed": 1}

    mock_coll = MagicMock()
    mock_coll.query.return_value = []
    mock_coll.stats = SimpleNamespace(doc_count=1)
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=entries),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", side_effect=lambda path, **_kw: chunks_by_path[path]),
        patch.object(zv, "zvec_ingest_rows", side_effect=fake_ingest),
    ):
        res = zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    assert attempted == ["bad.odt", "good.odt"]
    assert res["failed_files"] == ["bad.odt"]
    assert res["indexed_paragraphs"] == 1
    assert res["upserted"] == 1


def test_zvec_maintain_broken_embedder_stops_before_delete(tmp_path):
    """A RuntimeError from the per-file embedder probe stops maintain before deleting existing rows."""
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 1}),
        encoding="utf-8",
    )
    doc = tmp_path / "note.odt"
    doc.write_text("x", encoding="utf-8")
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=10.0, name="note.odt")
    chunk = ParagraphChunk(
        doc_url=entry.url,
        para_index=0,
        char_start=0,
        char_end=5,
        text="hello",
        content_hash="abc",
        file_mtime=10.0,
        doc_path=str(doc),
    )

    mock_coll = MagicMock()
    mock_coll.query.return_value = []
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", side_effect=RuntimeError("out of memory")),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(zv, "zvec_ingest_rows") as mock_ingest,
    ):
        with pytest.raises(RuntimeError, match="out of memory"):
            zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    mock_coll.delete_by_filter.assert_not_called()
    mock_ingest.assert_not_called()


def test_zvec_maintain_tracks_and_purges_deleted_files(tmp_path):
    """maintain_folder_zvec records indexed files so deleting a file purges it on the next run."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, get_all_indexed_urls_in_db
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 0}),
        encoding="utf-8",
    )
    doc = tmp_path / "gone.odt"
    doc.write_text("x", encoding="utf-8")
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=10.0, name="gone.odt")
    chunk = ParagraphChunk(
        doc_url=entry.url,
        para_index=0,
        char_start=0,
        char_end=5,
        text="hello",
        content_hash="abc",
        file_mtime=10.0,
        doc_path=str(doc),
    )

    mock_coll = MagicMock()
    mock_coll.query.return_value = []
    mock_coll.stats = SimpleNamespace(doc_count=1)
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(zv, "zvec_ingest_rows", return_value={"upserted": 1, "indexed": 1}),
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert entry.url in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()

    mock_coll.query.return_value = [{"file_mtime": entry.modified}]
    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.venv.embeddings_sqlite.mark_file_indexed_in_db") as mock_mark,
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")
    mock_mark.assert_not_called()

    mock_coll.delete_by_filter.reset_mock()
    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[]),
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    mock_coll.delete_by_filter.assert_called_once_with(f'doc_url = "{entry.url}"')
    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert entry.url not in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()


def test_stable_doc_id_distinguishes_char_offsets():
    """Two sub-chunks with identical text in the same paragraph must not share an id."""
    base = {"doc_url": "file:///tmp/Writing/foo.odt", "para_index": 3, "content_hash": "deadbeef12345678"}
    first = zv._stable_doc_id({**base, "char_start": 0, "char_end": 10})
    second = zv._stable_doc_id({**base, "char_start": 10, "char_end": 20})
    assert first != second


def test_zvec_maintain_probe_failure_keeps_ingest_dim(tmp_path):
    """When the initial dim probe fails, maintain must keep the real dim returned by ingest."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    meta_path = meta_dir / "corpus_meta.json"
    meta_path.write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 0}),
        encoding="utf-8",
    )
    doc = tmp_path / "note.odt"
    doc.write_text("x", encoding="utf-8")
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=10.0, name="note.odt")
    chunk = ParagraphChunk(
        doc_url=entry.url,
        para_index=0,
        char_start=0,
        char_end=5,
        text="hello",
        content_hash="abc",
        file_mtime=10.0,
        doc_path=str(doc),
    )

    mock_coll = MagicMock()
    mock_coll.query.return_value = []
    mock_coll.stats = SimpleNamespace(doc_count=1)
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", side_effect=[RuntimeError("probe boom"), [[0.1, 0.2, 0.3, 0.4]]]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(zv, "zvec_ingest_rows", return_value={"upserted": 1, "indexed": 1, "dim": 4}),
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    assert json.loads(meta_path.read_text(encoding="utf-8"))["dim"] == "4"


def test_zvec_maintain_probe_failure_preserves_existing_dim(tmp_path):
    """When the dim probe fails and no file is ingested, an existing dim is not overwritten."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    meta_path = meta_dir / "corpus_meta.json"
    meta_path.write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 1, "dim": "4"}),
        encoding="utf-8",
    )
    doc = tmp_path / "note.odt"
    doc.write_text("x", encoding="utf-8")
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=10.0, name="note.odt")

    mock_coll = MagicMock()
    mock_coll.query.return_value = [{"file_mtime": 10.0}]
    mock_coll.stats = SimpleNamespace(doc_count=1)
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", side_effect=RuntimeError("probe boom")),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", side_effect=RuntimeError("skip")),
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    assert json.loads(meta_path.read_text(encoding="utf-8"))["dim"] == "4"


def test_zvec_maintain_final_open_failure_preserves_chunk_count(tmp_path):
    """When the final open fails, maintain preserves chunk_count from meta and returns it."""
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    meta_path = meta_dir / "corpus_meta.json"
    meta_path.write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 3, "dim": "4"}),
        encoding="utf-8",
    )
    doc = tmp_path / "note.odt"
    doc.write_text("x", encoding="utf-8")
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=10.0, name="note.odt")

    mock_coll = MagicMock()
    mock_coll.query.return_value = [{"file_mtime": 10.0}]
    coll_path = str(meta_dir / "zvec_collection")

    # Calls: 1=purge open, 2=mtime probe open, 3=final count open (raises)
    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_open_for_search", side_effect=[mock_coll, mock_coll, RuntimeError("locked")]),
        patch.object(zv, "_embed_texts", return_value=[[0.1, 0.2, 0.3, 0.4]]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(0, [])),
    ):
        res = zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    assert json.loads(meta_path.read_text(encoding="utf-8"))["chunk_count"] == "3"
    assert res["row_count"] == 3


def test_zvec_maintain_purge_open_failure_keeps_tracking_row(tmp_path):
    """When the zvec store exists and purge open fails, deleted URLs stay tracked."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, ensure_schema, get_all_indexed_urls_in_db, mark_file_indexed_in_db
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    coll_dir = meta_dir / "zvec_collection"
    coll_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 1}),
        encoding="utf-8",
    )
    gone_url = (tmp_path / "gone.odt").as_uri()
    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        ensure_schema(conn, with_fts=False, with_vec=False)
        mark_file_indexed_in_db(conn, gone_url, 10.0, indexed_at=10.0)
    finally:
        conn.close()

    mock_coll = MagicMock()
    mock_coll.stats = SimpleNamespace(doc_count=1)

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_open_for_search", side_effect=[RuntimeError("locked"), mock_coll]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=coll_dir),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[]),
    ):
        zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert gone_url in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()


def test_zvec_maintain_delete_failure_skips_reingest_and_reports_file(tmp_path):
    """A failing delete_by_filter during per-file refresh skips ingest and records the file."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
        json.dumps({"schema_version": EMBEDDINGS_SCHEMA_VERSION, "embedding_model": "m", "chunk_count": 1}),
        encoding="utf-8",
    )
    doc = tmp_path / "note.odt"
    doc.write_text("x", encoding="utf-8")
    entry = WriterFileEntry(path=str(doc), url=doc.as_uri(), modified=20.0, name="note.odt")
    chunk = ParagraphChunk(
        doc_url=entry.url,
        para_index=0,
        char_start=0,
        char_end=5,
        text="hello",
        content_hash="abc",
        file_mtime=20.0,
        doc_path=str(doc),
    )

    mock_coll = MagicMock()
    mock_coll.query.return_value = []
    mock_coll.delete_by_filter.side_effect = RuntimeError("delete failed")
    mock_coll.stats = SimpleNamespace(doc_count=1)
    coll_path = str(meta_dir / "zvec_collection")

    with (
        patch.object(zv, "HAS_ZVEC", True),
        patch.object(zv, "zvec", MagicMock()),
        patch.object(zv, "_COLL_CACHE", {coll_path: mock_coll}),
        patch.object(zv, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.zvec_collection_path", return_value=meta_dir / "zvec_collection"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(zv, "zvec_ingest_rows") as mock_ingest,
    ):
        res = zv.maintain_folder_zvec(str(tmp_path), "m", mode="incremental")

    mock_coll.delete_by_filter.assert_called_once_with(f'doc_url = "{entry.url}"')
    mock_ingest.assert_not_called()
    assert res["failed_files"] == ["note.odt"]
    assert res["indexed_paragraphs"] == 0
