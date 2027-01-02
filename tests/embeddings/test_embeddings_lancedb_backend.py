# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Basic tests for the LanceDB side-by-side backend (plugin.embeddings.venv.embeddings_lancedb)."""

from __future__ import annotations

import pytest

from plugin.embeddings.venv import embeddings_lancedb as ld


def test_stable_doc_id_shape():
    """_stable_doc_id produces a non-empty str for a typical row dict."""
    row = {"doc_url": "file:///tmp/Writing/foo.odt", "para_index": 3, "char_start": 10, "char_end": 42, "content_hash": "deadbeef12345678", "text": "hello world", "file_mtime": 1710000000.0}
    doc_id = ld._stable_doc_id(row)
    assert isinstance(doc_id, str) and len(doc_id) > 0
    assert "foo.odt" in doc_id or "deadbeef" in doc_id


def test_hit_shape_helper_does_not_crash_on_minimal_dict():
    """_shape_hit must tolerate a minimal dictionary representing a LanceDB search result."""
    doc = {"doc_url": "file:///tmp/x.odt", "body": "snippet here", "para_index": 2, "content_hash": "abc123hash", "_score": 0.91}
    h = ld._shape_hit(doc)
    assert h["doc_url"] == "file:///tmp/x.odt"
    assert "snippet" in h["snippet"]
    assert h["para_index"] == 2
    assert abs(h["score"] - 0.91) < 1e-6


def test_hit_shape_helper_with_distance():
    """_shape_hit must tolerate _distance and convert it to score."""
    doc = {"doc_url": "file:///tmp/x.odt", "body": "snippet here", "para_index": 2, "content_hash": "abc123hash", "_distance": 0.25}
    h = ld._shape_hit(doc)
    assert h["doc_url"] == "file:///tmp/x.odt"
    assert abs(h["score"] - 0.75) < 1e-6


@pytest.mark.skipif(not ld.HAS_LANCEDB, reason="lancedb not installed")
def test_maintain_lancedb_incremental_does_not_clear(tmp_path):
    from plugin.embeddings.venv.embeddings_lancedb import maintain_folder_lancedb
    import json

    listing_root = str(tmp_path)
    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir()
    meta_path = meta_dir / "corpus_meta.json"

    with open(meta_path, "w") as m:
        json.dump({"schema_version": "v3", "chunk_count": 10, "embedding_model": "test-model"}, m)

    out = maintain_folder_lancedb(listing_root, "test-model", mode="incremental")
    assert out["indexed_paragraphs"] == 0
    assert out["mode"] == "incremental"
    assert out["row_count"] == 10
    assert out["indexed_paragraphs"] == 0


def test_maintain_lancedb_cold_proceeds(tmp_path):
    from plugin.embeddings.venv.embeddings_lancedb import maintain_folder_lancedb

    listing_root = str(tmp_path)
    try:
        out = maintain_folder_lancedb(listing_root, "test-model", mode="cold")
        assert out["mode"] in ["cold", "lancedb"]
    except Exception as e:
        assert "LanceDB backend selected but the 'lancedb' package is not importable" in str(e)

from unittest.mock import Mock, patch

@pytest.mark.skipif(not ld.HAS_LANCEDB, reason="lancedb package not installed in this test python")
def test_lancedb_ingest_bad_dimension_no_overwrite():
    """LanceDB dimension mismatch shouldn't overwrite the whole table on open_table exception."""
    db_mock = Mock()
    # Mock open_table to raise an Exception (like corrupted or missing)
    db_mock.open_table.side_effect = Exception("test exception")

    with patch("plugin.embeddings.venv.embeddings_lancedb.lancedb.connect", return_value=db_mock):
        # Run _get_or_create_table, catching the db creation
        ld._get_or_create_table("dummy_path", 384)

    # Assert create_table was called, but NOT with mode="overwrite"
    db_mock.create_table.assert_called_once()
    kwargs = db_mock.create_table.call_args.kwargs
    assert "mode" not in kwargs or kwargs.get("mode") != "overwrite"


@pytest.mark.skipif(not ld.HAS_LANCEDB, reason="lancedb package not installed in this test python")
def test_lancedb_dimension_read_list_size_typeerror():
    """LanceDB dimension matching should handle TypeError safely and not overwrite table."""
    db_mock = Mock()
    tbl_mock = Mock()
    db_mock.open_table.return_value = tbl_mock

    schema_mock = Mock()
    field_mock = Mock()

    # Using PropertyMock to raise a TypeError when list_size is accessed
    class CustomTypeMock(Mock):
        @property
        def list_size(self):
            raise TypeError("dim error")

    type_mock = CustomTypeMock()

    field_mock.type = type_mock
    schema_mock.field.return_value = field_mock
    tbl_mock.schema = schema_mock

    with patch("plugin.embeddings.venv.embeddings_lancedb.lancedb.connect", return_value=db_mock):
        res = ld._get_or_create_table("dummy_path", 384)

    # Should just return the table and catch the TypeError, NOT recreate table with overwrite
    assert res == tbl_mock
    # create_table should NOT have been called
    db_mock.create_table.assert_not_called()


@pytest.mark.skipif(not ld.HAS_LANCEDB, reason="lancedb package not installed in this test python")
def test_lancedb_dimension_read_list_size():
    """LanceDB dimension matching should read from schema field type.list_size, not value_type."""
    db_mock = Mock()
    tbl_mock = Mock()
    db_mock.open_table.return_value = tbl_mock

    schema_mock = Mock()
    field_mock = Mock()
    type_mock = Mock()

    # Mock list_size = 384
    type_mock.list_size = 384
    field_mock.type = type_mock
    schema_mock.field.return_value = field_mock
    tbl_mock.schema = schema_mock

    with patch("plugin.embeddings.venv.embeddings_lancedb.lancedb.connect", return_value=db_mock):
        res = ld._get_or_create_table("dummy_path", 384)

    # Should just return the table if dimensions match
    assert res == tbl_mock
    # create_table should not be called
    db_mock.create_table.assert_not_called()


@pytest.mark.parametrize(
    ("stored_delta", "expect_ingest"),
    [
        (-0.5, True),  # file is newer by < 1 s: must re-index
        (0.5, False),  # file is older by < 1 s: within rounding tolerance
        (1.0, True),  # file is older by >= 1 s: must re-index
    ],
)
def test_lancedb_maintain_mtime_staleness_rule(tmp_path, stored_delta, expect_ingest):
    """maintain_folder_lancedb matches file_is_stale_in_db's asymmetric 1 s tolerance."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = [
        {"file_mtime": current_mtime + stored_delta}
    ]
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows", return_value={"upserted": 1, "indexed": 1}) as mock_ingest,
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    assert (mock_ingest.call_count == 1) is expect_ingest


def test_lancedb_maintain_continues_past_ingest_failure(tmp_path):
    """A failing lancedb ingest on the first file records it in failed_files and still indexes later files."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = []
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=entries),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", side_effect=lambda path, **_kw: chunks_by_path[path]),
        patch.object(ld, "lancedb_ingest_rows", side_effect=fake_ingest),
    ):
        res = ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    assert attempted == ["bad.odt", "good.odt"]
    assert res["failed_files"] == ["bad.odt"]
    assert res["indexed_paragraphs"] == 1
    assert res["upserted"] == 1


def test_lancedb_maintain_broken_embedder_stops_before_delete(tmp_path):
    """A RuntimeError from the per-file embedder probe stops maintain before deleting existing rows."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = []

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", side_effect=RuntimeError("out of memory")),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows") as mock_ingest,
    ):
        with pytest.raises(RuntimeError, match="out of memory"):
            ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    mock_tbl.delete.assert_not_called()
    mock_ingest.assert_not_called()


def test_lancedb_maintain_tracks_and_purges_deleted_files(tmp_path):
    """maintain_folder_lancedb records indexed files so deleting a file purges it on the next run."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = []
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows", return_value={"upserted": 1, "indexed": 1}),
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert entry.url in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()

    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = [
        {"file_mtime": entry.modified}
    ]
    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.venv.embeddings_sqlite.mark_file_indexed_in_db") as mock_mark,
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")
    mock_mark.assert_not_called()

    mock_tbl.delete.reset_mock()
    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[]),
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    mock_tbl.delete.assert_called_once_with(f"doc_url = '{entry.url}'")
    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert entry.url not in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()


def test_stable_doc_id_distinguishes_char_offsets():
    """Two sub-chunks with identical text in the same paragraph must not share an id."""
    base = {"doc_url": "file:///tmp/Writing/foo.odt", "para_index": 3, "content_hash": "deadbeef12345678"}
    first = ld._stable_doc_id({**base, "char_start": 0, "char_end": 10})
    second = ld._stable_doc_id({**base, "char_start": 10, "char_end": 20})
    assert first != second


def test_lancedb_maintain_delete_failure_skips_reingest(tmp_path):
    """A failing tbl.delete during per-file refresh skips ingest and marking and records the file."""
    import json
    from unittest.mock import MagicMock

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, get_all_indexed_urls_in_db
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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = []
    mock_tbl.delete.side_effect = RuntimeError("delete failed")
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows") as mock_ingest,
    ):
        res = ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    mock_tbl.delete.assert_called_once_with(f"doc_url = '{entry.url}'")
    mock_ingest.assert_not_called()
    assert res["failed_files"] == ["note.odt"]
    assert res["indexed_paragraphs"] == 0
    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert entry.url not in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()


def test_lancedb_maintain_probe_failure_keeps_ingest_dim(tmp_path):
    """When the initial dim probe fails, maintain must keep the real dim returned by ingest."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = []
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", side_effect=[RuntimeError("probe boom"), [[0.1, 0.2, 0.3, 0.4]]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows", return_value={"upserted": 1, "indexed": 1, "dim": 4}),
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    assert json.loads(meta_path.read_text(encoding="utf-8"))["dim"] == "4"


def test_lancedb_maintain_missing_table_still_ingests(tmp_path):
    """When no LanceDB table exists yet on first build, maintain still ingests."""
    import json
    from unittest.mock import MagicMock

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
    (meta_dir / "corpus_meta.json").write_text(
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

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", side_effect=FileNotFoundError("Table not found")),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows", return_value={"upserted": 1, "indexed": 1, "dim": 2}) as mock_ingest,
    ):
        res = ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    mock_ingest.assert_called_once()
    assert res["failed_files"] == []
    assert res["indexed_paragraphs"] == 1


def test_lancedb_maintain_probe_failure_preserves_existing_dim(tmp_path):
    """When the dim probe fails and no file is ingested, an existing dim is not overwritten."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = [{"file_mtime": 10.0}]
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch.object(ld, "_embed_texts", side_effect=RuntimeError("probe boom")),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", side_effect=RuntimeError("skip")),
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    assert json.loads(meta_path.read_text(encoding="utf-8"))["dim"] == "4"


def test_lancedb_maintain_final_open_failure_preserves_chunk_count(tmp_path):
    """When the final open fails, maintain preserves chunk_count from meta and returns it."""
    import json
    from unittest.mock import MagicMock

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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = [{"file_mtime": 10.0}]

    # Calls: 1=purge open, 2=mtime probe open, 3=final count open (raises)
    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", side_effect=[mock_tbl, mock_tbl, RuntimeError("locked")]),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2, 0.3, 0.4]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(0, [])),
    ):
        res = ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    assert json.loads(meta_path.read_text(encoding="utf-8"))["chunk_count"] == "3"
    assert res["row_count"] == 3


def test_lancedb_maintain_purge_open_failure_keeps_tracking_row(tmp_path):
    """When the table directory exists and purge open fails, deleted URLs stay tracked."""
    import json
    from unittest.mock import MagicMock

    from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, ensure_schema, get_all_indexed_urls_in_db, mark_file_indexed_in_db
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    table_dir = meta_dir / "lancedb" / "wa_folder_corpus.lance"
    table_dir.mkdir(parents=True)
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

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", side_effect=RuntimeError("locked")),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[]),
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert gone_url in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()


def test_lancedb_maintain_purge_delete_failure_keeps_tracking_row(tmp_path):
    """When tbl.delete raises during stale purge, the deleted URL stays tracked for retry."""
    import json
    from unittest.mock import MagicMock

    from plugin.embeddings.venv.embeddings_sqlite import connect_corpus_db, ensure_schema, get_all_indexed_urls_in_db, mark_file_indexed_in_db
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    meta_dir.mkdir(parents=True)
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

    mock_tbl = MagicMock()
    mock_tbl.delete.side_effect = RuntimeError("delete failed")
    mock_tbl.__len__.return_value = 1

    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", return_value=mock_tbl),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[]),
    ):
        ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    mock_tbl.delete.assert_called_once_with(f"doc_url = '{gone_url}'")
    conn = connect_corpus_db(meta_dir / "corpus.db")
    try:
        assert gone_url in get_all_indexed_urls_in_db(conn)
    finally:
        conn.close()


def test_lancedb_maintain_refresh_open_failure_skips_reingest(tmp_path):
    """When the table directory exists and per-file refresh open fails, skip ingest and report the file."""
    import json
    from unittest.mock import MagicMock

    from plugin.embeddings.embeddings_fs import ParagraphChunk, WriterFileEntry
    from plugin.framework.constants import EMBEDDINGS_SCHEMA_VERSION

    meta_dir = tmp_path / "writeragent_embeddings"
    table_dir = meta_dir / "lancedb" / "wa_folder_corpus.lance"
    table_dir.mkdir(parents=True)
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

    mock_tbl = MagicMock()
    mock_tbl.search.return_value.where.return_value.limit.return_value.to_list.return_value = []
    mock_tbl.__len__.return_value = 1

    # Calls: 1=purge open, 2=mtime probe open, 3=per-file refresh open (raises), 4=final count open
    with (
        patch.object(ld, "HAS_LANCEDB", True),
        patch.object(ld, "lancedb", MagicMock()),
        patch.object(ld, "_open_for_search", side_effect=[mock_tbl, mock_tbl, RuntimeError("transient lock"), mock_tbl]),
        patch.object(ld, "_embed_texts", return_value=[[0.1, 0.2]]),
        patch("plugin.embeddings.embeddings_cache.lancedb_collection_path", return_value=meta_dir / "lancedb"),
        patch("plugin.embeddings.embeddings_fs.guess_indexable_paths", return_value=[entry]),
        patch("plugin.embeddings.embeddings_fs.indexable_chunks_from_path", return_value=(1, [chunk])),
        patch.object(ld, "lancedb_ingest_rows") as mock_ingest,
    ):
        res = ld.maintain_folder_lancedb(str(tmp_path), "m", mode="incremental")

    mock_ingest.assert_not_called()
    assert res["failed_files"] == ["note.odt"]
    assert res["indexed_paragraphs"] == 0
