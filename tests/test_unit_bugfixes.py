"""Регрессии по аудиту: точные дубликаты, миграция путей, очистка, FTS, сортировка."""

from __future__ import annotations

import os
from pathlib import Path

from app.catalog import Catalog
from app.duplicate_search import DuplicateSearchController, SearchConfig


def _add(cat: Catalog, path: Path, *, folder: Path | None = None, size: int | None = None, mtime: int | None = None):
    st = path.stat() if path.exists() else None
    cat.upsert_photos([{
        "path": str(path),
        "folder": str(folder or path.parent),
        "name": path.name,
        "size": int(size if size is not None else (st.st_size if st else 1)),
        "mtime": int(mtime if mtime is not None else (int(st.st_mtime) if st else 1)),
    }])


def test_exact_groups_use_sha256_without_embeddings(tmp_path):
    """Точные копии находятся и без DINOv2/pHash: по SHA-256, а не по pHash."""
    lib = tmp_path / "lib"
    lib.mkdir()
    a = lib / "a.jpg"
    b = lib / "b.jpg"
    same_size_other = lib / "c.jpg"
    a.write_bytes(b"same bytes")
    b.write_bytes(b"same bytes")
    same_size_other.write_bytes(b"diff bytes")  # тот же размер, другое содержимое

    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    for p in (a, b, same_size_other):
        _add(cat, p)
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))

    groups, cancelled = ctrl._compute_exact_groups(None)

    assert cancelled is False
    assert [set(g) for g in groups] == [set(map(str, (a, b)))]
    assert str(same_size_other) not in {p for g in groups for p in g}
    # SHA-256 попал в кэш, чтобы не хешировать повторно
    assert cat.sha_cache([str(a)])[str(a)][2]


def test_move_and_rename_migrate_rating_semantic_embeddings_and_errors(tmp_path):
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    p = old / "a.jpg"
    p.write_bytes(b"x")
    _add(cat, p)
    cat.set_rating(str(p), 8)
    cat.apply_tags([str(p)], add=["trip"])
    cat.upsert_semantic([(str(p), "00", b"sem", 0.0, 1)])
    cat.upsert_embeddings([(str(p), "dinov2_small", "m", "v", 1, 1, b"vec")])
    cat.record_ml_error(str(p), "bad")

    # перенос фото (переименование внутри папки / перемещение)
    moved = new / "a.jpg"
    cat.move_photos([(str(p), str(moved))])
    assert cat.rating_for_photo(str(moved)) == 8
    assert cat.tags_for_photo(str(moved)) == ["trip"]
    assert cat.get_semantic(str(moved)) is not None
    assert cat.get_semantic(str(p)) is None
    assert cat.paths_with_embedding([str(moved)], "dinov2_small", "v") == {str(moved)}
    assert [r["path"] for r in cat.ml_errors()] == [str(moved)]

    # переименование папки
    renamed = tmp_path / "renamed"
    new.rename(renamed)
    cat.rename_folder(str(new), str(renamed))
    final = renamed / "a.jpg"
    assert cat.rating_for_photo(str(final)) == 8
    assert cat.tags_for_photo(str(final)) == ["trip"]
    assert cat.get_semantic(str(final)) is not None
    assert cat.paths_with_embedding([str(final)], "dinov2_small", "v") == {str(final)}
    assert [r["path"] for r in cat.ml_errors()] == [str(final)]


def test_delete_cleans_dependent_rows_and_does_not_resurrect_rating(tmp_path):
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    folder = tmp_path / "f"
    folder.mkdir()
    p = folder / "a.jpg"
    p.write_bytes(b"x")
    _add(cat, p)
    cat.set_rating(str(p), 7)
    cat.upsert_semantic([(str(p), "00", b"sem", 0.0, 1)])
    cat.upsert_embeddings([(str(p), "dinov2_small", "m", "v", 1, 1, b"vec")])
    cat.record_ml_error(str(p), "bad")

    # повторное удаление после remove_photos не должно уводить счётчик в минус
    cat.remove_photos([str(p)])
    _add(cat, p, folder=folder, size=1, mtime=1)  # другая строка с тем же путём
    cat.set_rating(str(p), 3)
    cat.remove_photo(str(p))
    assert cat.rating_for_photo(str(p)) == 0
    p.write_bytes(b"y")
    _add(cat, p)
    assert cat.rating_for_photo(str(p)) == 0
    assert cat.get_semantic(str(p)) is None
    assert cat.paths_with_embedding([str(p)], "dinov2_small", "v") == set()
    assert cat.ml_errors() == []

    # счётчик папки не уходит в минус при повторном remove_photo
    _add(cat, p, folder=folder, size=1, mtime=1)
    cat.replace_root_scan(str(folder), {str(folder): 1})
    cat.remove_photos([str(p)])
    cat.remove_photo(str(p))
    assert cat.get_folders()[0]["photo_count"] == 0


def test_populate_fts_backfills_existing_photos(tmp_path):
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    f = tmp_path / "f"
    f.mkdir()
    p = f / "holiday-photo.jpg"
    p.write_bytes(b"x")
    _add(cat, p)
    conn = cat._conn()
    conn.execute("DELETE FROM photos_fts")  # как после миграции/пересоздания индекса
    conn.commit()
    conn.close()
    assert cat.search_photos("holiday") == []
    cat.populate_fts()
    assert [r["name"] for r in cat.search_photos("holiday")] == ["holiday-photo.jpg"]
    cat.populate_fts()  # повторный проход ничего не ломает
    assert [r["name"] for r in cat.search_photos("holiday")] == ["holiday-photo.jpg"]


def test_tag_views_sort_date_and_size_like_other_views(tmp_path):
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    folder = tmp_path / "f"
    folder.mkdir()
    rows = [("a.jpg", 100, 10), ("b.jpg", 300, 30), ("c.jpg", 200, 20)]
    for name, mtime, size in rows:
        p = folder / name
        p.write_bytes(b"x")
        _add(cat, p, size=size, mtime=mtime)
        cat.set_rating(str(p), 5)
        cat.apply_tags([str(p)], add=["t"])

    for fn in (lambda **kw: cat.photos_with_tag("t", **kw), lambda **kw: cat.photos_with_any_tag(**kw)):
        assert [r["name"] for r in fn(sort="date", reverse=False)] == ["a.jpg", "c.jpg", "b.jpg"]
        assert [r["name"] for r in fn(sort="size", reverse=False)] == ["a.jpg", "c.jpg", "b.jpg"]
    # режим «Оценённые» тоже уважает выбранную сортировку (без sort — rating desc)
    assert [r["name"] for r in cat.photos_with_ratings(sort="date", reverse=False)] == ["a.jpg", "c.jpg", "b.jpg"]
    assert [r["name"] for r in cat.photos_with_ratings(sort="size", reverse=True)] == ["b.jpg", "c.jpg", "a.jpg"]
    assert [r["name"] for r in cat.photos_with_ratings()] == ["a.jpg", "b.jpg", "c.jpg"]


def test_stage_c_prepares_features_with_real_size_and_mtime(tmp_path, monkeypatch):
    import app.duplicates_verify as verify_mod

    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    folder = tmp_path / "f"
    folder.mkdir()
    a = folder / "a.jpg"
    b = folder / "b.jpg"
    a.write_bytes(b"a" * 123)
    b.write_bytes(b"b" * 456)
    _add(cat, a, size=123, mtime=111)
    _add(cat, b, size=456, mtime=222)
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    calls = []

    class FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, path, size, mtime, _force=False):
            calls.append((path, size, mtime))
            return True

        def match_pair(self, a, b):
            return 0

    monkeypatch.setattr(verify_mod, "FeatureStore", FakeStore)
    cfg = SearchConfig(use_faces=False, use_objects=False, semantic_threshold=0.5)
    ctrl._stage_c_verify([(str(a), str(b), 0.9)], cfg)
    assert calls == [(str(a), 123, 111), (str(b), 456, 222)]


def test_ml_embedding_mtimes_detects_changed_file(tmp_path, monkeypatch):
    import app.ml_indexer as ml_indexer_mod
    from PIL import Image

    folder = tmp_path / "f"
    folder.mkdir()
    p = folder / "a.jpg"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(p, "JPEG")
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    _add(cat, p)
    ml_mod = ml_indexer_mod.ml
    monkeypatch.setattr(ml_mod, "model_version", lambda: "v1")
    # старый вектор с другим mtime
    old_mtime = int(p.stat().st_mtime) - 100
    cat.upsert_embeddings([(str(p), ml_mod.SPACE, ml_mod.MODEL_ID, "v1", ml_mod.DIM, old_mtime, b"\0" * 16)])

    import numpy as np
    monkeypatch.setattr(ml_mod, "encode_images", lambda images, threads=4: [np.ones(ml_mod.DIM, dtype=np.float32)])

    indexer = ml_indexer_mod.MlIndexer(cat)
    indexer._run()

    assert indexer.indexed == 1
    assert cat.embedding_mtimes(ml_mod.SPACE, "v1", ml_mod.DIM)[str(p)] == int(p.stat().st_mtime)


def test_scan_keeps_catalog_rows_for_unreadable_subfolder(tmp_path, monkeypatch):
    import app.workers as workers_mod

    lib = tmp_path / "lib"
    sub = lib / "private"
    sub.mkdir(parents=True)
    photo = sub / "a.jpg"
    photo.write_bytes(b"x")
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    cat.add_root(str(lib))
    worker = workers_mod.Worker(str(tmp_path / "thumbs"), str(tmp_path / "catalog.db"),
                                str(tmp_path / "similarity.db"))
    worker.scanRoot(str(lib))
    assert cat.get_photo(str(photo)) is not None
    # как после обработки folderScanned в MainWindow
    cat.replace_root_scan(str(lib), {str(lib): 1, str(sub): 1})

    real_scandir = os.scandir

    def fake_scandir(path):
        if os.path.normpath(str(path)) == os.path.normpath(str(sub)):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(workers_mod.os, "scandir", fake_scandir)
    worker.scanRoot(str(lib))
    # ошибка доступа не должна трактоваться как удаление папки и её фото
    assert cat.get_photo(str(photo)) is not None
    assert any(f["path"] == str(sub) for f in cat.get_folders())


def test_folder_manager_requests_scan_for_added_root(tmp_path, monkeypatch):
    from app.views.folder_manager import FolderManagerDialog
    from PySide6.QtWidgets import QApplication, QFileDialog

    app = QApplication.instance() or QApplication([])
    cat = Catalog(tmp_path / "catalog.db", tmp_path / "similarity.db")
    new_folder = tmp_path / "new"
    new_folder.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(new_folder))
    dlg = FolderManagerDialog(cat)
    seen = []
    dlg.scanRequested.connect(seen.append)
    dlg._on_add()
    assert seen == [str(new_folder)]


def test_cluster_verified_pairs_splits_chain_without_losing_members():
    from app.duplicates_util import cluster_verified_pairs

    names = [f"/p/{i:02d}.jpg" for i in range(30)]
    pairs = [(names[i], names[i + 1], 0.9, {}) for i in range(len(names) - 1)]
    order = {name: i for i, name in enumerate(names)}
    groups = cluster_verified_pairs(pairs)
    assert len(groups) > 1
    assert all(2 <= len(g) <= 12 for g in groups)
    assert sorted(p for g in groups for p in g) == sorted(names)
    # кусок длинной цепочки должен быть связным отрезком, а не случайным
    # набором далёких друг от друга вершин
    for group in groups:
        pos = sorted(order[p] for p in group)
        assert pos[-1] - pos[0] + 1 == len(pos)


def test_ann_candidates_handles_missing_first_embedding():
    import numpy as np
    from app.ann import ann_candidates

    v = np.ones(16, dtype=np.float32)
    embeddings = {"/b.jpg": v, "/c.jpg": v}
    paths = ["/missing.jpg", "/b.jpg", "/c.jpg"]
    pairs = ann_candidates(
        paths=paths, loader=lambda p: embeddings.get(p), bands=4, bits=4
    )
    assert ("/b.jpg", "/c.jpg") in pairs


def test_collapsed_task_queue_fits_title_and_buttons(tmp_path):
    from app.main_window import MainWindow
    from app.ui.task_queue import TaskPriority
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        q = win._task_queue
        q.add_task("a", "Задача A", priority=TaskPriority.NORMAL)
        q.add_task("b", "Задача B", priority=TaskPriority.LOW)
        q.add_task("c", "Задача C", priority=TaskPriority.LOW)
        q._expanded = False
        q._toggle.setText("▸")
        q._fit()
        win._position_task_queue()
        app.processEvents()
        title_needed = q._title.sizeHint().width()
        assert q._title.width() >= title_needed, (q._title.width(), title_needed)
        # и панель остаётся компактной, а не разворачивается на 420+
        assert q.width() < 300, q.width()
    finally:
        win.close()
