"""Разделение библиотеки (catalog.db) и кеша дубликатов (similarity.db)."""

import os
import sqlite3
import time
from pathlib import Path

from app.catalog import Catalog
from app.features import prune_feature_cache, relocate_feature_cache
from app.qt_limits import clamp_int32

SIM_TABLES = {
    "file_hashes",
    "photo_semantic",
    "duplicate_cache_meta",
    "duplicate_cache_groups",
}


def _tables(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def _photo(folder: str, name: str, size: int = 10, mtime: int = 100):
    return {
        "path": os.path.join(folder, name),
        "folder": folder,
        "name": name,
        "size": size,
        "mtime": mtime,
    }


def test_cache_tables_live_in_separate_database(tmp_path):
    cat = Catalog(tmp_path / "catalog.db")
    folder = str(tmp_path / "lib")
    cat.upsert_photos([_photo(folder, "a.jpg")])
    path = os.path.join(folder, "a.jpg")
    cat.hash_cache_put(path, 10, 100, "sha", "dhash")
    cat.upsert_semantic([(path, "abcd", None, None, 100)])
    cat.save_duplicate_cache(None, 7, False, (1, 10, 100, 100), [], [])

    main_tables = _tables(Path(cat.db_path))
    sim_tables = _tables(Path(cat.similarity_path))
    assert not (main_tables & SIM_TABLES), main_tables
    assert SIM_TABLES <= sim_tables, sim_tables
    assert {"photos", "folders", "photo_tags"} <= main_tables

    conn = sqlite3.connect(cat.similarity_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert "photo_embeddings" in sim_tables
        assert conn.execute("SELECT dhash FROM file_hashes").fetchone()[0] == "dhash"
    finally:
        conn.close()

    # межбазовые запросы репозиториев работают как раньше
    assert cat.hash_cache_get(path)["sha256"] == "sha"
    assert cat.get_semantic(path)["phash"] == "abcd"
    assert cat.hash_pending_count() == 0


def test_scope_queries_join_library_and_cache(tmp_path):
    """JOIN/subquery между catalog.db и similarity.db по path (не rowid)."""
    cat = Catalog(tmp_path / "catalog.db")
    a_dir, b_dir = str(tmp_path / "a"), str(tmp_path / "b")
    cat.upsert_photos([
        _photo(a_dir, "a.jpg"),
        _photo(b_dir, "b.jpg"),
    ])
    a, b = os.path.join(a_dir, "a.jpg"), os.path.join(b_dir, "b.jpg")
    cat.upsert_semantic([(a, "aa", None, None, 100), (b, "bb", None, None, 100)])

    scope = cat.get_semantic_paths_in_scope(a_dir)
    assert [r["path"] for r in scope] == [a]
    assert cat.hash_pending_count() == 2  # оба файла ещё не хешированы
    cat.hash_cache_put(a, 10, 100, "sha", "dhash")
    assert cat.hash_pending_count() == 1


def _make_legacy_db(db: Path):
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE file_hashes(
            path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime INTEGER NOT NULL,
            sha256 TEXT, dhash TEXT);
        CREATE TABLE photo_semantic(
            path TEXT PRIMARY KEY, phash TEXT, embedding BLOB,
            exif_dt REAL, mtime INTEGER);
        CREATE TABLE duplicate_cache_meta(
            scope TEXT NOT NULL, threshold INTEGER NOT NULL,
            features_on INTEGER NOT NULL, sig_count INTEGER NOT NULL,
            sig_sum_size INTEGER NOT NULL, sig_min_mtime INTEGER NOT NULL,
            sig_max_mtime INTEGER NOT NULL,
            PRIMARY KEY(scope, threshold, features_on));
        CREATE TABLE duplicate_cache_groups(
            scope TEXT NOT NULL, threshold INTEGER NOT NULL,
            features_on INTEGER NOT NULL, kind TEXT NOT NULL,
            group_id INTEGER NOT NULL, path TEXT NOT NULL);
        """
    )
    conn.executemany(
        "INSERT INTO file_hashes VALUES(?,?,?,?,?)",
        [(f"/p/{i}.jpg", i, i, f"s{i}", f"d{i}") for i in range(2500)],
    )
    conn.execute("INSERT INTO photo_semantic VALUES('/p/1.jpg','ff',x'00',NULL,1)")
    conn.execute("INSERT INTO duplicate_cache_meta VALUES('',7,1,1,2,3,4)")
    conn.executemany(
        "INSERT INTO duplicate_cache_groups"
        "(scope,threshold,features_on,kind,group_id,path) VALUES('',7,1,?,?,?)",
        [("exact", 0, "/p/1.jpg"), ("exact", 0, "/p/2.jpg")],
    )
    conn.commit()
    conn.close()


def test_legacy_cache_tables_are_migrated_and_dropped(tmp_path):
    db = tmp_path / "catalog.db"
    _make_legacy_db(db)

    cat = Catalog(db)
    assert cat.vacuum_pending, "после миграции нужен фоновый VACUUM"
    assert cat.hash_cache_get("/p/7.jpg")["dhash"] == "d7"
    assert cat.get_semantic("/p/1.jpg")["phash"] == "ff"
    loaded = cat.load_duplicate_cache(None, 7, True, (1, 2, 3, 4))
    assert loaded is not None and loaded[0] == [["/p/1.jpg", "/p/2.jpg"]]

    assert not (_tables(db) & SIM_TABLES), "старые таблицы удалены из catalog.db"
    conn = sqlite3.connect(cat.similarity_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM file_hashes").fetchone()[0] == 2500
    finally:
        conn.close()

    # повторное открытие не теряет данные и не переносит ничего заново.
    # Флаг VACUUM теперь живёт на диске: если процесс упал до фоновой
    # оптимизации, следующий запуск должен узнать о ней (этап 3 F.23).
    cat2 = Catalog(db)
    assert cat2.vacuum_pending
    assert len(cat2.hash_cache_all()) == 2500


def test_partial_duplicate_cache_is_checkpointed_and_dropped(tmp_path):
    """Чекпойнты поиска: пишутся отдельно, не ломают полный кэш, чистятся."""
    cat = Catalog(tmp_path / "catalog.db")
    folder = str(tmp_path / "ph")
    names = ("a.jpg", "b.jpg", "c.jpg", "d.jpg")
    cat.upsert_photos([_photo(folder, n) for n in names])
    a, b, c, d = (os.path.join(folder, n) for n in names)

    # полный кэш области уже есть (прошлый удачный поиск)
    sig = cat.scope_signature(None)
    cat.save_duplicate_cache(None, 16, True, sig, [[a, b]], [])
    assert cat.load_duplicate_cache(None, 16, True, sig) is not None

    # чекпойнт нового поиска дописывает пары, не удаляя полный кэш
    cat.save_partial_duplicate_cache(None, 16, False, [], [[a, b], [b, c]])
    partial = cat.load_partial_duplicate_cache(None)
    assert partial is not None
    _exact, similar = partial
    assert sorted(sorted(g) for g in similar) == sorted([[a, b], [b, c]])
    assert cat.load_duplicate_cache(None, 16, True, sig) is not None

    # чистка в начале нового поиска удаляет только частичные строки и
    # только своей области
    sub = str(tmp_path / "ph" / "sub")
    cat.save_partial_duplicate_cache(sub, 16, False, [], [[c, d]])
    cat.drop_partial_duplicate_cache(sub)
    assert cat.load_partial_duplicate_cache(sub) is None
    assert cat.load_partial_duplicate_cache(None) is not None

    cat.drop_partial_duplicate_cache(None)
    assert cat.load_partial_duplicate_cache(None) is None
    assert cat.load_duplicate_cache(None, 16, True, sig) is not None

    # пары до верификации (pending) видны только при восстановлении
    cat.save_partial_duplicate_cache(None, 16, False, [], [], [[c, d]])
    assert cat.load_partial_duplicate_cache(None) is None
    pending = cat.load_partial_duplicate_cache(None, include_pending=True)
    assert pending is not None and pending[1] == [[c, d]]
    assert cat.load_duplicate_cache(None, 16, True, sig) is not None

    # старый полный кэш с features_on=0 не смешивается с частичными строками
    sig_legacy = cat.scope_signature(None)
    cat.save_duplicate_cache(None, 16, False, sig_legacy, [[a, b]], [])
    cat.save_partial_duplicate_cache(None, 16, False, [], [], [[c, d]])
    legacy = cat.load_duplicate_cache(None, 16, False, sig_legacy)
    assert legacy is not None and legacy[0] == [[a, b]] and legacy[1] == [], legacy
    cat.drop_partial_duplicate_cache(None)
    assert cat.load_partial_duplicate_cache(None, include_pending=True) is None
    assert cat.load_duplicate_cache(None, 16, False, sig_legacy) is not None


def test_features_dir_is_next_to_similarity_db(tmp_path):
    sim = tmp_path / "similarity" / "similarity.db"
    cat = Catalog(tmp_path / "catalog.db", similarity_path=sim)
    assert cat.features_dir == str(tmp_path / "similarity" / "features")

    old = tmp_path / "features"
    old.mkdir()
    (old / "x.npz").write_bytes(b"x")
    assert relocate_feature_cache(str(old), cat.features_dir)
    assert not old.exists()
    assert (tmp_path / "similarity" / "features" / "x.npz").exists()


def test_prune_feature_cache_by_size_and_age(tmp_path):
    cache = tmp_path / "features"
    cache.mkdir()
    now = time.time()
    for i in range(4):
        p = cache / f"{i}.npz"
        p.write_bytes(b"x" * 100)
        # 0 и 1 — старые, 2 и 3 — свежие
        os.utime(p, (now - 400 * 86400 - i, now - 400 * 86400 - i))
    for i in (2, 3):
        os.utime(cache / f"{i}.npz", (now, now))
    (cache / "notes.txt").write_bytes(b"keep")

    removed, freed = prune_feature_cache(str(cache), max_bytes=0, max_age_days=365)
    assert removed == 4 and freed == 400
    assert not any(cache.glob("*.npz"))
    assert (cache / "notes.txt").exists()


def test_clamp_int32():
    assert clamp_int32(5) == 5
    assert clamp_int32(2**40) == 2_147_483_647
    assert clamp_int32(-(2**40)) == -2_147_483_648
    assert clamp_int32(None) == 0
