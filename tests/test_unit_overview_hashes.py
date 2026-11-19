"""Unit-тесты: перенос кэша хешей при move_photos и фильтр обзора по расширениям."""

import os

from app.catalog import Catalog


def _photo(folder, name, size=100, mtime=1000):
    return {"path": os.path.join(folder, name), "folder": folder, "name": name, "size": size, "mtime": mtime}


def test_move_photos_carries_hash_cache(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    src = str(tmp_path / "a")
    dst = str(tmp_path / "b")
    cat.upsert_photos([_photo(src, "x.jpg", 100, 1000)])
    old = os.path.join(src, "x.jpg")
    new = os.path.join(dst, "x.jpg")
    cat.hash_cache_put(old, 100, 1000, "deadbeef", "0123456789abcdef")

    cat.move_photos([(old, new)])

    assert cat.hash_cache_get(old) is None
    got = cat.hash_cache_get(new)
    assert got is not None
    assert got["sha256"] == "deadbeef"
    assert got["dhash"] == "0123456789abcdef"


def test_overview_filters_extensions_before_limit(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    # 5 неподдерживаемых файлов с именами, идущими первыми по алфавиту
    junk = [_photo(folder, f"a{i}.txt") for i in range(5)]
    good = [_photo(folder, f"z{i}.JPG") for i in range(3)]
    cat.upsert_photos(junk + good)

    exts = {".jpg", ".png"}
    assert cat.count_photos_by_ext(exts) == 3
    rows = cat.get_photos_by_ext(exts, "name", False, limit=2)
    assert [r["name"] for r in rows] == ["z0.JPG", "z1.JPG"]


def test_overview_empty_ext_set_returns_nothing(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([_photo(folder, "a.jpg")])
    assert cat.count_photos_by_ext(set()) == 0
    assert cat.get_photos_by_ext(set(), "name", False) == []


def test_ext_filter_is_ascii_case_insensitive(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([_photo(folder, "A.JPG"), _photo(folder, "b.PnG"), _photo(folder, "c.txt")])
    assert cat.count_photos_by_ext({".jpg", ".png"}) == 2
    assert {r["name"] for r in cat.get_photos(folder, exts={".jpg", ".png"})} == {"A.JPG", "b.PnG"}


def test_sync_folder_removes_stale_hash_and_resets_duration(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([_photo(folder, "v.mp4", 100, 1000)])
    path = os.path.join(folder, "v.mp4")
    cat.update_photo_meta(path, 1920, 1080, "", "thumb.jpg", 42)
    cat.hash_cache_put(path, 100, 1000, "sha", "dhash")
    assert cat.get_photo(path)["duration"] == 42

    # файл изменился: duration и кэш превью/метаданных должны сброситься
    cat.sync_folder(folder, [_photo(folder, "v.mp4", 200, 2000)])
    row = cat.get_photo(path)
    assert row["duration"] is None
    assert row["width"] is None and row["thumb"] is None

    # файл исчез: строка фото и его хеш удаляются
    cat.hash_cache_put(path, 200, 2000, "sha", "dhash")
    cat.sync_folder(folder, [])
    assert cat.get_photo(path) is None
    assert cat.hash_cache_get(path) is None


def test_upsert_photos_resets_duration_on_change(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([_photo(folder, "v.mp4", 100, 1000)])
    path = os.path.join(folder, "v.mp4")
    cat.update_photo_meta(path, 10, 10, "", "", 99)
    cat.upsert_photos([_photo(folder, "v.mp4", 100, 1000)])
    assert cat.get_photo(path)["duration"] == 99  # не изменился — сохраняем
    cat.upsert_photos([_photo(folder, "v.mp4", 300, 3000)])
    assert cat.get_photo(path)["duration"] is None


def test_prune_missing_folders_drops_photos_and_hashes(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    root = str(tmp_path / "r")
    gone = os.path.join(root, "gone")
    kept = os.path.join(root, "kept")
    cat.upsert_photos([_photo(gone, "a.jpg"), _photo(kept, "b.jpg")])
    cat.replace_root_scan(root, {gone: 1, kept: 1})
    for name, folder in (("a.jpg", gone), ("b.jpg", kept)):
        cat.hash_cache_put(os.path.join(folder, name), 100, 1000, "sha", "dhash")

    cat.prune_missing_folders(root, {kept})
    assert cat.get_photo(os.path.join(gone, "a.jpg")) is None
    assert cat.hash_cache_get(os.path.join(gone, "a.jpg")) is None
    assert cat.get_photo(os.path.join(kept, "b.jpg")) is not None
    assert cat.hash_cache_get(os.path.join(kept, "b.jpg")) is not None


def test_drop_folders_drops_photos_and_hashes(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([_photo(folder, "a.jpg")])
    path = os.path.join(folder, "a.jpg")
    cat.hash_cache_put(path, 100, 1000, "sha", "dhash")

    cat.drop_folders([folder])
    assert cat.get_photo(path) is None
    assert cat.hash_cache_get(path) is None


def test_remove_missing_photos_drops_hashes(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([_photo(folder, "a.jpg"), _photo(folder, "b.jpg")])
    gone = os.path.join(folder, "a.jpg")
    cat.hash_cache_put(gone, 100, 1000, "sha", "dhash")

    cat.remove_missing_photos(folder, {os.path.join(folder, "b.jpg")})
    assert cat.get_photo(gone) is None
    assert cat.hash_cache_get(gone) is None


def test_prune_outside_roots_drops_orphan_photos_and_hashes(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    root = str(tmp_path / "r")
    cat.add_root(root)
    cat.replace_root_scan(root, {root: 1})
    cat.upsert_photos([_photo(root, "keep.jpg")])
    orphan_folder = str(tmp_path / "Downloads")
    orphan = os.path.join(orphan_folder, "old.jpg")
    conn = cat._conn()
    conn.execute(
        "INSERT INTO folders(path,parent,name,photo_count) VALUES(?,?,?,?)",
        (orphan_folder, str(tmp_path), "Downloads", 1),
    )
    conn.execute(
        "INSERT INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
        (orphan, orphan_folder, "old.jpg", 100, 1000),
    )
    conn.commit()
    conn.close()
    cat.hash_cache_put(orphan, 100, 1000, "sha", "dhash")

    removed = cat.prune_outside_roots()
    assert removed >= 1
    assert cat.get_photo(orphan) is None
    assert cat.hash_cache_get(orphan) is None
    assert cat.get_photo(os.path.join(root, "keep.jpg")) is not None

