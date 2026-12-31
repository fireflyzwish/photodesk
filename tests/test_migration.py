"""Тест миграции старой БД (v7) → текущая (v16)."""

import sqlite3
from pathlib import Path

from app.catalog import Catalog


def test_migration_v7_to_v16(tmp_path: Path):
    db = tmp_path / "old.db"
    sim = tmp_path / "similarity" / "old_similarity.db"
    sim.parent.mkdir(parents=True, exist_ok=True)

    # Создаём старую схему v7 (без v8/v9/v10)
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE folders(path TEXT PRIMARY KEY, parent TEXT, name TEXT NOT NULL, photo_count INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE photos(path TEXT PRIMARY KEY, folder TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL, width INTEGER, height INTEGER, exif_dt TEXT, thumb TEXT, duration INTEGER);
        CREATE TABLE roots(path TEXT PRIMARY KEY, mode TEXT NOT NULL DEFAULT 'always');
        CREATE TABLE folder_scan(path TEXT PRIMARY KEY, dir_mtime INTEGER NOT NULL);
        CREATE TABLE tags(name TEXT PRIMARY KEY COLLATE NOCASE);
        CREATE TABLE photo_tags(path TEXT NOT NULL, tag TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY(path, tag));
        CREATE TABLE photos_fts(path, name, folder, tags);
    """)
    # similarity.db старой схемы
    sconn = sqlite3.connect(str(sim))
    sconn.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE file_hashes(path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime INTEGER NOT NULL, sha256 TEXT, dhash TEXT);
        CREATE TABLE photo_semantic(path TEXT PRIMARY KEY, phash TEXT, embedding BLOB, exif_dt REAL, mtime INTEGER, emb_ver INTEGER NOT NULL DEFAULT 0);
    """)
    sconn.commit()
    sconn.close()
    conn.execute(
        "INSERT INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
        ("/lib/a.jpg", "/lib", "a.jpg", 10, 1),
    )
    conn.execute(
        "INSERT INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
        ("/lib/doc.pdf", "/lib", "doc.pdf", 10, 1),
    )
    conn.execute("PRAGMA user_version=7")
    conn.commit()
    conn.close()

    # Открываем через Catalog — должна пройти миграция
    cat = Catalog(db, similarity_path=sim)
    conn = sqlite3.connect(str(db))
    try:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    assert ver == 16, f"expected 16, got {ver}"

    # Проверяем колонку color в tags (миграция 13)
    conn = sqlite3.connect(str(db))
    try:
        tag_cols = {r[1] for r in conn.execute("PRAGMA table_info(tags)")}
    finally:
        conn.close()
    assert "color" in tag_cols

    # Проверяем таблицу corrupted_files
    conn = sqlite3.connect(str(db))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "corrupted_files" in tables
    assert "photo_ratings" in tables
    assert "ml_errors" in tables

    # Документы вычищены миграцией 14, фото осталось
    conn = sqlite3.connect(str(db))
    try:
        paths = {r[0] for r in conn.execute("SELECT path FROM photos")}
    finally:
        conn.close()
    assert paths == {"/lib/a.jpg"}

    # Проверяем колонку block_sha256 в similarity.db
    sconn = sqlite3.connect(str(sim))
    try:
        cols = {r[1] for r in sconn.execute("PRAGMA table_info(file_hashes)")}
    finally:
        sconn.close()
    assert "block_sha256" in cols

def test_migrations_are_recorded_per_version(tmp_path: Path):
    cat = Catalog(tmp_path / "fresh.db")
    conn = sqlite3.connect(str(cat.db_path))
    try:
        versions = [
            r[0] for r in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
        # миграция 10 (legacy clip_embedding) удалена вместе с CLIP/SigLIP-полем
        assert versions == [2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16]
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
    finally:
        conn.close()


def test_failed_migration_is_rolled_back():
    import pytest
    from app.migrations import Migration, MigrationRunner

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE marker(v INTEGER)")
    runner = MigrationRunner(conn, ":memory:")

    def boom(c):
        c.execute("INSERT INTO marker VALUES(1)")
        c.execute(
            "INSERT INTO schema_migrations(version,name,applied_at) VALUES(5,'boom',0)"
        )
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        runner.apply(Migration(5, "boom", boom))

    assert conn.execute("SELECT COUNT(*) FROM marker").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 0
    assert runner.current_version() == 0
