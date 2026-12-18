"""Smoke-тесты: открытие БД и прохождение миграций."""

import sqlite3
from pathlib import Path

from app.catalog import Catalog


def test_db_opens(tmp_path: Path):
    db = tmp_path / "t.db"
    cat = Catalog(db, similarity_path=tmp_path / "similarity" / "s.db")
    conn = cat._conn()
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    finally:
        conn.close()
    assert "photos" in tables
    assert "folders" in tables
    assert "photos_fts" in tables


def test_migrations_current_version(tmp_path: Path):
    db = tmp_path / "t.db"
    cat = Catalog(db, similarity_path=tmp_path / "similarity" / "s.db")
    conn = sqlite3.connect(str(db))
    try:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    assert ver == 13, f"expected user_version 13, got {ver}"


def test_similarity_db_opens(tmp_path: Path):
    db = tmp_path / "t.db"
    sim = tmp_path / "similarity" / "s.db"
    cat = Catalog(db, similarity_path=sim)
    assert sim.exists()
    conn = sqlite3.connect(str(sim))
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    finally:
        conn.close()
    assert "file_hashes" in tables
    assert "photo_semantic" in tables