"""Оптимизации БД: fp16-эмбеддинги, WAL-лимит, лишний индекс, лимит ошибок ML."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pytest
from app.catalog import WAL_SIZE_LIMIT_BYTES, Catalog


@pytest.fixture()
def cat(tmp_path: Path) -> Catalog:
    return Catalog(tmp_path / "catalog.db", similarity_path=tmp_path / "sim.db")


def test_embeddings_are_stored_as_float16_and_read_back(cat: Catalog):
    vec = np.linspace(-1.0, 1.0, 16, dtype=np.float32)
    path = "/lib/a.jpg"
    cat.upsert_photos([{
        "path": path, "folder": "/lib", "name": "a.jpg", "size": 456, "mtime": 123,
    }])
    cat.upsert_embeddings([
        (path, "dinov2_small", "m", "v", 16, 123, 456, vec.tobytes()),
    ])
    conn = sqlite3.connect(cat.similarity_path)
    try:
        raw = conn.execute("SELECT embedding FROM photo_embeddings WHERE path=?", (path,)).fetchone()[0]
    finally:
        conn.close()
    assert len(raw) == 16 * 2, "новый вектор должен храниться как float16 (2 байта/коорд.)"

    got = cat.get_space_embedding(path, "dinov2_small", "v")
    assert got is not None and got.dtype == np.float32 and got.shape == (16,)
    assert np.allclose(got, vec, atol=1e-3)

    items = cat.get_space_items("dinov2_small", "v", 16)
    assert len(items) == 1
    assert np.allclose(items[0]["embedding"], vec, atol=1e-3)

    got_list = cat.get_embeddings("dinov2_small", "v")
    assert len(got_list) == 1 and np.allclose(got_list[0]["embedding"], vec, atol=1e-3)


def test_legacy_float32_blob_is_readable_and_compacted(cat: Catalog):
    vec = np.linspace(0.0, 1.0, 16, dtype=np.float32)
    conn = sqlite3.connect(cat.similarity_path)
    try:
        conn.execute(
            "INSERT INTO photo_embeddings"
            "(path,space,model_id,model_version,dim,mtime,size,embedding) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("/old.jpg", "dinov2_small", "m", "v", 16, 1, 2, vec.tobytes()),
        )
        conn.commit()
    finally:
        conn.close()
    got = cat.get_space_embedding("/old.jpg", "dinov2_small", "v")
    assert got is not None and np.allclose(got, vec, atol=1e-5)

    assert cat.compact_embeddings(batch_size=10) == 1
    conn = sqlite3.connect(cat.similarity_path)
    try:
        raw = conn.execute(
            "SELECT embedding FROM photo_embeddings WHERE path='/old.jpg'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert len(raw) == 16 * 2
    got = cat.get_space_embedding("/old.jpg", "dinov2_small", "v")
    assert got is not None and np.allclose(got, vec, atol=1e-3)


def test_wal_size_limit_is_set_on_connections(cat: Catalog):
    conn = cat._conn()
    try:
        assert conn.execute("PRAGMA main.journal_size_limit").fetchone()[0] == WAL_SIZE_LIMIT_BYTES
        assert conn.execute("PRAGMA sim.journal_size_limit").fetchone()[0] == WAL_SIZE_LIMIT_BYTES
    finally:
        conn.close()


def test_wal_checkpoint_and_optimize_stats_do_not_fail(cat: Catalog):
    cat.upsert_photos([{
        "path": "/lib/a.jpg", "folder": "/lib", "name": "a.jpg", "size": 1, "mtime": 1,
    }])
    assert cat.wal_checkpoint(truncate=True) is True
    cat.optimize_stats()


def test_redundant_folder_index_is_dropped(cat: Catalog):
    conn = sqlite3.connect(cat.db_path)
    try:
        indexes = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='photos'"
            )
        }
    finally:
        conn.close()
    assert "idx_photos_folder" not in indexes
    assert "idx_photos_folder_name" in indexes
    assert "idx_photos_folder_mtime" in indexes


def test_ml_errors_are_pruned_to_newest(cat: Catalog):
    cat.record_ml_errors([(f"/lib/f{i}.jpg", "bad") for i in range(10)])
    conn = sqlite3.connect(cat.db_path)
    try:
        for i in range(10):
            conn.execute(
                "UPDATE ml_errors SET updated_at=? WHERE path=?",
                (1000 + i, f"/lib/f{i}.jpg"),
            )
        conn.commit()
    finally:
        conn.close()

    removed = cat.prune_ml_errors(keep=3)
    assert removed == 7
    assert cat.ml_error_count() == 3
    kept = {r["path"] for r in cat.ml_errors()}
    assert kept == {"/lib/f7.jpg", "/lib/f8.jpg", "/lib/f9.jpg"}
