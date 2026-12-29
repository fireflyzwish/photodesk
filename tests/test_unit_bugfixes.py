"""Регрессии по аудиту: точные дубликаты, миграция путей, очистка, FTS, сортировка."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from app.catalog import Catalog
from app.duplicate_search import DuplicateSearchController, SearchConfig


@pytest.fixture(scope="module", autouse=True)
def _qt_app():
    """QApplication для тестов с виджетами (в т.ч. при запуске файла отдельно)."""
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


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
    # finding 3: embedding_mtimes теперь возвращает (mtime, size)
    assert cat.embedding_mtimes(ml_mod.SPACE, "v1", ml_mod.DIM)[str(p)] == (
        int(p.stat().st_mtime), p.stat().st_size,
    )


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


def test_new_photo_after_scan_is_hashed_and_ml_indexed(tmp_path, monkeypatch):
    """Новое фото, появившееся после скана, подхватывают hash и ML-индексатор."""
    import time

    import numpy as np
    from app import onnx_embeddings as ml
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ml, "is_available", lambda *a, **k: True)
    monkeypatch.setattr(ml, "model_version", lambda *a, **k: "scan-test")
    monkeypatch.setattr(
        ml, "encode_images",
        lambda images, threads=4: [np.ones(ml.DIM, dtype=np.float32) for _ in images],
    )
    root = tmp_path / "lib"
    root.mkdir()
    a = root / "a.jpg"
    b = root / "b.jpg"
    from PIL import Image
    Image.new("RGB", (12, 12), (10, 20, 30)).save(a, "JPEG")

    def pump_until(pred, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            app.processEvents()
            if pred():
                return True
            time.sleep(0.01)
        return False

    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root))
        win._scan_root(str(root), select=False)
        assert pump_until(
            lambda: not win._scanning_roots_snapshot()
            and not win._ml_active
            and not win._hash_svc.running
            and str(a) in win.catalog.embedding_mtimes(ml.SPACE, "scan-test", ml.DIM)
            and win.catalog.hash_cache_get(str(a)) is not None
        ), "первый скан не завершил hash/ML"

        Image.new("RGB", (14, 14), (200, 100, 50)).save(b, "JPEG")
        win._scan_root(str(root), select=False)
        assert pump_until(
            lambda: not win._scanning_roots_snapshot()
            and not win._ml_active
            and not win._hash_svc.running
            and str(b) in win.catalog.embedding_mtimes(ml.SPACE, "scan-test", ml.DIM)
            and win.catalog.hash_cache_get(str(b)) is not None
        ), "новое фото после скана не получило hash/ML-вектор"
    finally:
        win.close()


def test_scan_change_restarts_running_hash_and_requests_ml_rescan(tmp_path, monkeypatch):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    original_hash = win._hash_svc
    original_ml = win._ml_indexer
    try:
        class FakeHash:
            running = True

            def __init__(self):
                self.starts = 0

            def start(self):
                self.starts += 1

        class FakeML:
            running = True

            def __init__(self):
                self.starts = 0

            def start(self):
                self.starts += 1

        fake_hash = FakeHash()
        fake_ml = FakeML()
        win._hash_svc = fake_hash
        win._ml_indexer = fake_ml
        win._ml_active = True
        import app.onnx_embeddings as ml
        monkeypatch.setattr(ml, "is_available", lambda *a, **k: True)
        win._scan_had_changes = True
        win._on_root_folders_scanned(str(tmp_path / "lib"))
        assert fake_hash.starts == 1, "работающий hash не получил запрос на доп. проход"
        assert win._ml_rescan_requested, "ML-индексатору не выставлен запрос на повторный проход"
        # завершение текущего ML-прохода должно запустить отложенный
        fake_ml.running = False
        win._on_ml_finished(False)
        assert fake_ml.starts == 1
    finally:
        win._hash_svc = original_hash
        win._ml_indexer = original_ml
        win._ml_rescan_requested = False
        win._ml_active = False
        win.close()


def test_scan_all_without_always_roots_does_not_leave_stuck_scan_task(tmp_path):
    from app.main_window import MainWindow

    root = tmp_path / "lib"
    root.mkdir()
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root), "once")
        win._scan_all(False)
        assert "scan" not in win._task_queue._tasks
        assert not win._scanning_roots_snapshot()
    finally:
        win.close()


def test_only_photos_and_videos_supported_and_old_docs_stripped(tmp_path):
    from app import imaging
    from app.views.file_types import FILE_TYPE_GROUPS

    assert set(FILE_TYPE_GROUPS) == {"Изображения", "Видео"}
    assert ".pdf" not in imaging.ALL_SUPPORTED_EXTS
    assert ".txt" not in imaging.ALL_SUPPORTED_EXTS
    assert not hasattr(imaging, "is_document")
    prev = imaging._allowed_exts()
    try:
        imaging.set_allowed_exts([".jpg", ".pdf", ".txt"])
        assert imaging.is_supported("a.jpg")
        assert not imaging.is_supported("a.pdf")
        assert not imaging.is_supported("a.txt")
    finally:
        imaging.set_allowed_exts(prev)

    # старый INI с включёнными документами очищается при запуске
    from app.config import settings
    from app.main_window import MainWindow
    s = settings()
    s.setValue("file_types/enabled", ".jpg,.pdf,.txt,.mp4")
    s.setValue("file_types/migrated_v2", "true")
    s.sync()
    win = MainWindow(tmp_path / "data")
    try:
        enabled = {x for x in str(win.settings.value("file_types/enabled", "")).split(",") if x}
        assert ".jpg" in enabled and ".mp4" in enabled
        assert ".pdf" not in enabled and ".txt" not in enabled
        assert not imaging.is_supported("doc.pdf")
        assert imaging.is_supported("photo.jpg")
    finally:
        win.close()


def test_external_file_move_updates_size_and_mtime_immediately(tmp_path):
    import shutil

    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        src_dir = tmp_path / "src"
        dst_dir = tmp_path / "dst"
        src_dir.mkdir()
        dst_dir.mkdir()
        src = src_dir / "photo.jpg"
        src.write_bytes(b"photo-bytes-12345")
        dst = dst_dir / "photo.jpg"
        shutil.move(str(src), str(dst))
        assert win._commit_file_moves([(str(src), str(dst))]) is True
        row = win.catalog.get_photo(str(dst))
        assert row is not None
        assert row["size"] == dst.stat().st_size > 0
        assert row["mtime"] == int(dst.stat().st_mtime)
    finally:
        win.close()


def test_ml_indexer_can_pause_and_resume_from_task_queue(tmp_path):
    from app.main_window import MainWindow
    from app.ui.task_queue import TaskPriority

    win = MainWindow(tmp_path / "data")
    try:
        win._task_queue.add_task(
            "ml", "ML", cancellable=True, pausable=True, priority=TaskPriority.LOW
        )
        idx = win._ml_indexer
        idx._running = True
        try:
            win._on_task_pause_requested("ml")
            assert idx.paused
            assert win._task_queue._tasks["ml"].is_paused()
            win._on_task_pause_requested("ml")
            assert not idx.paused
            assert not win._task_queue._tasks["ml"].is_paused()
        finally:
            idx._pause.set()
            idx._running = False
    finally:
        win.close()


def test_thumb_strip_mouse_wheel_emits_navigation_steps():
    from app.views.thumb_strip import ThumbStrip
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    strip = ThumbStrip()
    strip.resize(420, 88)
    strip.addPhoto(None, "a")
    strip.addPhoto(None, "b")
    strip.show()
    app.processEvents()
    steps = []
    strip.stepRequested.connect(steps.append)
    try:
        def wheel(dy):
            ev = QWheelEvent(
                QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, dy),
                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase, False,
            )
            QApplication.sendEvent(strip._buttons[0], ev)

        wheel(-120)
        wheel(120)
        assert steps == [1, -1]
    finally:
        strip.deleteLater()


def _folder_entry(path: Path, name: str, count: int = 1, parent: Path | None = None) -> dict:
    return {
        "path": str(path),
        "parent": str(parent) if parent is not None else None,
        "name": name,
        "photo_count": count,
    }


def test_folder_tree_multi_selection_and_context_menu_keeps_selection(tmp_path):
    from app.views.folder_tree import FolderTree
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QTreeWidget

    app = QApplication.instance() or QApplication([])
    root = tmp_path / "lib"
    a = root / "a"
    b = root / "b"
    for d in (root, a, b):
        d.mkdir(parents=True)
    tree = FolderTree()
    tree.resize(320, 400)
    tree.rebuild([
        _folder_entry(root, "lib", 2),
        _folder_entry(a, "a", 1, root),
        _folder_entry(b, "b", 1, root),
    ])
    tree.materialize_all()
    tree.show()
    app.processEvents()
    try:
        assert tree.selectionMode() == QTreeWidget.SelectionMode.ExtendedSelection
        item_a = next(it for it in tree._iter_items() if it.text(0) == "a")
        item_b = next(it for it in tree._iter_items() if it.text(0) == "b")
        item_a.setSelected(True)
        item_b.setSelected(True)
        assert set(tree.selected_folder_paths()) == {str(a), str(b)}

        # правый клик по одной из выделенных папок сохраняет группу
        item_a.parent().setExpanded(True)
        tree.scrollToItem(item_a)
        tree.doItemsLayout()
        app.processEvents()
        got = []
        tree.folderContextMenuRequested.connect(lambda _pos, p: got.append(p))
        tree._on_context_menu(tree.visualItemRect(item_a).center())
        assert got and got[-1] == str(a)
        assert set(tree.selected_folder_paths()) == {str(a), str(b)}

        # правый клик по невыделенной папке выбирает только её
        item_b.setSelected(False)
        assert tree.selected_folder_paths() == [str(a)]
        tree._on_context_menu(tree.visualItemRect(item_b).center())
        assert tree.selected_folder_paths() == [str(b)]
    finally:
        tree.deleteLater()


def test_folder_tree_internal_drag_move_emits_folders_dropped(tmp_path):
    from app.views.folder_tree import FolderTree
    from PySide6.QtCore import QEvent, QPoint, Qt
    from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    base = tmp_path / "base"
    parent = base / "parent"
    a = parent / "a"
    b = parent / "b"
    target = base / "target"
    for d in (parent, a, b, target):
        d.mkdir(parents=True)
    tree = FolderTree()
    tree.resize(320, 400)
    tree.rebuild([
        _folder_entry(base, "base", 4),
        _folder_entry(parent, "parent", 4, base),
        _folder_entry(a, "a", 1, parent),
        _folder_entry(b, "b", 1, parent),
        _folder_entry(target, "target", 1, base),
    ])
    tree.materialize_all()
    tree.show()
    app.processEvents()
    try:
        # a и b — источники, target — цель (видимые строки)
        base_item = next(it for it in tree._iter_items() if it.text(0) == "base")
        base_item.setExpanded(True)
        target_item = next(it for it in tree._iter_items() if it.text(0) == "target")
        parent_item = next(it for it in tree._iter_items() if it.text(0) == "parent")
        parent_item.setExpanded(True)
        tree.doItemsLayout()
        app.processEvents()
        pos = tree.visualItemRect(target_item).center()
        actions = Qt.DropAction.MoveAction | Qt.DropAction.CopyAction
        mime = tree._folder_mime([str(a), str(b)])
        enter = QDragEnterEvent(
            pos, actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        )
        move = QDragMoveEvent(
            pos, actions, mime, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier, QEvent.Type.DragMove,
        )
        drop = QDropEvent(
            pos, actions, mime, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        got = []
        tree.foldersMoved.connect(lambda srcs, t: got.append((srcs, t)))
        tree.dragEnterEvent(enter)
        assert enter.isAccepted()
        tree.dragMoveEvent(move)
        assert move.isAccepted()
        tree.dropEvent(drop)
        assert drop.isAccepted()
        assert got and got[0][1] == str(target)
        assert set(got[0][0]) == {os.path.normpath(str(a)), os.path.normpath(str(b))}

        # в себя/потомка и с конфликтом имён переносить нельзя
        assert tree._folder_drop_sources([str(a)], str(a)) == []
        sub = a / "sub"
        sub.mkdir()
        assert tree._folder_drop_sources([str(a)], str(sub)) == []
        conflict = target / "a"
        conflict.mkdir()
        assert tree._folder_drop_sources([str(a)], str(target)) == []
    finally:
        tree.deleteLater()


def test_move_folders_physical_catalog_and_current_folder(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        base = tmp_path / "base"
        src = base / "src"
        sub = src / "sub"
        target = base / "target"
        for d in (sub, target):
            d.mkdir(parents=True)
        photo = sub / "a.jpg"
        photo.write_bytes(b"x")
        _add(win.catalog, photo, folder=sub)
        win._current_folder = str(sub)

        win._move_folders([str(src)], str(target))

        moved = target / "src"
        assert moved.is_dir() and not src.exists()
        assert (moved / "sub" / "a.jpg").is_file()
        assert win.catalog.get_photo(str(photo)) is None
        assert win.catalog.get_photo(str(moved / "sub" / "a.jpg")) is not None
        assert win._current_folder == str(moved / "sub")
    finally:
        win.close()


def test_move_folders_rolls_back_on_catalog_error(tmp_path):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QMessageBox

    win = MainWindow(tmp_path / "data")
    try:
        base = tmp_path / "base"
        src = base / "src"
        target = base / "target"
        src.mkdir(parents=True)
        target.mkdir(parents=True)
        photo = src / "a.jpg"
        photo.write_bytes(b"x")
        _add(win.catalog, photo, folder=src)

        orig_warning = QMessageBox.warning
        QMessageBox.warning = lambda *a, **k: None  # type: ignore[method-assign]
        orig_rename = win.catalog.rename_folder
        win.catalog.rename_folder = lambda old, new: (_ for _ in ()).throw(  # type: ignore[method-assign]
            RuntimeError("db locked")
        )
        try:
            win._move_folders([str(src)], str(target))
        finally:
            win.catalog.rename_folder = orig_rename  # type: ignore[method-assign]
            QMessageBox.warning = orig_warning  # type: ignore[method-assign]

        assert src.is_dir() and (src / "a.jpg").is_file()
        assert not (target / "src").exists()
        assert win.catalog.get_photo(str(photo)) is not None
    finally:
        win.close()


def test_folder_bulk_tags_and_rating_include_nested_folders(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        lib = tmp_path / "lib"
        folder = lib / "trip"
        nested = folder / "day1"
        other = lib / "other"
        for d in (nested, other):
            d.mkdir(parents=True)
        p1 = folder / "a.jpg"
        p2 = nested / "b.jpg"
        p3 = other / "c.jpg"
        for p in (p1, p2, p3):
            p.write_bytes(b"x")
            _add(win.catalog, p, folder=p.parent)

        captured = []
        orig_open = win._open_tags_dialog
        win._open_tags_dialog = lambda paths: captured.append(list(paths))  # type: ignore[method-assign]
        try:
            win._open_tags_for_folders([str(folder)])
            win._rate_folders(7, [str(folder)])
        finally:
            win._open_tags_dialog = orig_open  # type: ignore[method-assign]

        assert len(captured) == 1
        for paths in captured:
            assert set(paths) == {str(p1), str(p2)}
            assert str(p3) not in paths
        assert win.catalog.rating_for_photo(str(p1)) == 7
        assert win.catalog.rating_for_photo(str(p2)) == 7
        assert win.catalog.rating_for_photo(str(p3)) == 0

        # оценка 0 снимает оценку у всего содержимого папок
        win._rate_folders(0, [str(folder)])
        assert win.catalog.rating_for_photo(str(p1)) == 0
        assert win.catalog.rating_for_photo(str(p2)) == 0
    finally:
        win.close()


def test_folder_context_menu_has_bulk_tags_and_rating():
    from app.ui.context_menus import ContextMenuFactory
    from PySide6.QtWidgets import QApplication, QMenu

    app = QApplication.instance() or QApplication([])
    called = []
    menu = ContextMenuFactory.create_folder_tree_menu(
        None,
        "/tmp/folder",
        on_scan=lambda: None,
        on_remove=lambda: None,
        on_rename=lambda: None,
        on_delete=lambda: None,
        on_tags=lambda: called.append("tags"),
        on_rating=lambda stars: called.append(("rating", stars)),
    )
    try:
        assert isinstance(menu, QMenu)
        texts = [a.text() for a in menu.actions()]
        assert any("Тег" in x for x in texts)
        assert any("Оценка" in x for x in texts)
        rating_menu = next(a.menu() for a in menu.actions() if a.menu() is not None)
        rating_menu.actions()[1].trigger()  # 1 ★
        tags_action = next(a for a in menu.actions() if "Тег" in a.text())
        tags_action.trigger()
        assert "tags" in called
        assert ("rating", 1) in called
    finally:
        menu.deleteLater()


def test_search_from_start_page_can_be_cleared(tmp_path):
    """Поиск со стартовой страницы не должен блокировать сброс фильтра."""
    from app.i18n import t
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win._startup_load()
        assert win.stack.currentWidget() is win.empty
        assert win._start_page_active and not win._user_navigated

        calls: list = []
        win._search_ctrl.schedule = lambda text, *a, **k: calls.append(("search", text))  # type: ignore[method-assign]
        win._lib_ctrl.load_overview = lambda *a, **k: calls.append(("overview",))  # type: ignore[method-assign]
        win.search.setText("img")
        win._flush_search()
        assert not win._start_page_active and win._user_navigated
        assert ("search", "img") in calls
        assert win.stack.currentWidget() is win.grid
        assert win._panel_title.text() == t("search_title_fmt", "Поиск: {text}").format(text="img")

        calls.clear()
        win.search.setText("")  # очистка поля / кнопка очистки
        assert calls == [("overview",)]
        assert win._search_text == ""
        assert win._panel_title.text() == t("all_photos", "Все фото")
        assert win.stack.currentWidget() is win.grid
        # отложенная защита стартовой страницы не должна вернуть пустую
        win._enforce_start_page()
        assert win.stack.currentWidget() is win.grid
    finally:
        win.close()


def test_search_enter_runs_immediately(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        calls: list = []
        win._search_ctrl.run_now = lambda text, *a, **k: calls.append(("now", text))  # type: ignore[method-assign]
        win._search_ctrl.schedule = lambda text, *a, **k: calls.append(("later", text))  # type: ignore[method-assign]
        win.search.setText("img")
        assert win._search_timer.isActive()
        win.search.returnPressed.emit()
        assert calls == [("now", "img")]
        assert not win._search_timer.isActive()
    finally:
        win.close()


def test_photo_page_reset_after_delete_selects_next_photo(tmp_path):
    from app.models import PhotoListModel
    from app.views.photo_page import PhotoPage
    from PIL import Image
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    folder = tmp_path / "lib"
    folder.mkdir()
    photos = []
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        p = folder / name
        Image.new("RGB", (8, 8), (10, 20, 30)).save(p)
        photos.append({
            "path": str(p), "folder": str(folder), "name": name,
            "size": p.stat().st_size, "mtime": int(p.stat().st_mtime),
        })
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.setPhotos(photos)
    page = PhotoPage(model)
    page.resize(800, 600)
    page.show()
    app.processEvents()
    back: list[int] = []
    page.backRequested.connect(lambda: back.append(1))
    try:
        page.open(1)
        assert page._pos == 1 and page._current_path == photos[1]["path"]

        # удалили текущее (b) — остаёмся в просмотрщике на следующем (c)
        model.setPhotos([photos[0], photos[2]])
        assert back == []
        assert page._pos == 1
        assert page._current_path == photos[2]["path"]

        # удалили последнее (c) — выбираем предыдущее (a)
        model.setPhotos([photos[0]])
        assert back == []
        assert page._pos == 0
        assert page._current_path == photos[0]["path"]

        # фото не осталось — только тогда возвращаемся в библиотеку
        model.setPhotos([])
        assert back == [1]
    finally:
        page.close()
        page.deleteLater()


def test_delete_current_photo_in_viewer_keeps_viewer_and_selects_next(tmp_path, monkeypatch):
    import time

    from app.main_window import MainWindow
    from PIL import Image
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        folder = tmp_path / "lib"
        folder.mkdir()
        paths: list[str] = []
        photos: list[dict] = []
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            p = folder / name
            Image.new("RGB", (8, 8), (10, 20, 30)).save(p)
            _add(win.catalog, p, folder=folder)
            paths.append(str(p))
            photos.append({
                "path": str(p), "folder": str(folder), "name": name,
                "size": p.stat().st_size, "mtime": int(p.stat().st_mtime),
            })

        win._start_page_active = False
        win._user_navigated = True
        win._current_folder = str(folder)
        win._lib_ctrl.current_folder = str(folder)
        win.model.setPhotos(photos)
        win._open_photo(1)
        assert win.pages.currentWidget() is win.photo_page
        assert win.photo_page._current_path == paths[1]

        def fake_recycle(items):
            removed: list[str] = []
            for item in items:
                os.remove(item)
                removed.append(item)
            return removed, []

        monkeypatch.setattr("app.main_window.move_to_recycle_bin", fake_recycle)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        win._delete_paths([paths[1]])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            app.processEvents()
            if (
                win.model.photoCount() == 2
                and win.photo_page._current_path == paths[2]
            ):
                break
            time.sleep(0.01)

        assert win.pages.currentWidget() is win.photo_page, "просмотрщик не должен закрываться"
        assert win.model.photoCount() == 2
        assert win.photo_page._current_path == paths[2]
        assert win.catalog.get_photo(paths[1]) is None
    finally:
        win.close()


def test_search_cache_invalidated_after_library_changes(tmp_path, monkeypatch):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from PySide6.QtWidgets import QMessageBox

    win = MainWindow(tmp_path / "data")
    try:
        folder = tmp_path / "lib"
        folder.mkdir()
        a = folder / "img_a.jpg"
        b = folder / "img_b.jpg"
        for p in (a, b):
            p.write_bytes(b"x")
            _add(win.catalog, p, folder=folder)
        photos = [
            {"path": str(p), "folder": str(folder), "name": p.name,
             "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)}
            for p in (a, b)
        ]
        win.model.catalog = win.catalog
        win.model.setPhotos(photos, force=True)

        key = ("img", "name", False, 0)
        win._search_ctrl.cache[key] = list(photos)
        def fake_recycle(items):
            for item in items:
                os.remove(item)
            return list(items), []
        monkeypatch.setattr("app.main_window.move_to_recycle_bin", fake_recycle)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        win._delete_paths([str(a)])
        assert win._search_ctrl.cache == {}

        # смена тегов через панель/менеджер тоже сбрасывает кэш и обновляет карточки
        win.catalog.apply_tags([str(b)], add=["trip"])
        win._search_ctrl.cache[key] = list(photos)
        win._on_tags_changed()
        assert win._search_ctrl.cache == {}
        row_b = next(p for p in win.model.photoList() if p["path"] == str(b))
        assert row_b["tags"] == "trip"
    finally:
        win.close()


def test_photo_page_rating_updates_correct_model_row_with_sections(tmp_path):
    from app.catalog import Catalog
    from app.models import PhotoListModel
    from app.views.photo_page import PhotoPage
    from PIL import Image
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    cat = Catalog(tmp_path / "c.db", tmp_path / "s.db")
    folder = tmp_path / "lib"
    folder.mkdir()
    photos = []
    for name in ("a.jpg", "b.jpg"):
        p = folder / name
        Image.new("RGB", (8, 8), (10, 20, 30)).save(p)
        _add(cat, p, folder=folder)
        photos.append({"path": str(p), "folder": str(folder), "name": name,
                       "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)})
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.catalog = cat
    model.current_mode = "tree"
    model.overlay_modes = {"tree"}
    model.show_rating_badges = True
    model.setPhotos(photos)
    # секция перед вторым фото: строка фото != позиция в photoList
    model.setSections({1: {"path": str(folder), "name": "lib"}})
    page = PhotoPage(model)
    page.resize(800, 600)
    page.show()
    app.processEvents()
    try:
        photo_rows = model.photoRows()
        assert len(photo_rows) == 2 and photo_rows[1] > 1
        page.open(photo_rows[1])
        assert page._pos == 1 and page._current_path == str(folder / "b.jpg")
        page._on_star_clicked(7)
        assert cat.rating_for_photo(str(folder / "b.jpg")) == 7
        row_b = photo_rows[1]
        assert model.data(model.index(row_b, 0), model.RatingRole) == 7
        assert model.data(model.index(photo_rows[0], 0), model.RatingRole) == 0
    finally:
        page.close()
        page.deleteLater()


def test_rename_current_photo_in_viewer_keeps_renamed_photo(tmp_path, monkeypatch):
    import time

    from app.main_window import MainWindow
    from PIL import Image
    from PySide6.QtWidgets import QApplication, QInputDialog

    app = QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        folder = tmp_path / "lib"
        folder.mkdir()
        paths = []
        photos = []
        for name in ("a.jpg", "z.jpg"):
            p = folder / name
            Image.new("RGB", (8, 8), (10, 20, 30)).save(p)
            _add(win.catalog, p, folder=folder)
            paths.append(str(p))
            photos.append({"path": str(p), "folder": str(folder), "name": name,
                           "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)})
        win._start_page_active = False
        win._user_navigated = True
        win.stack.setCurrentWidget(win.grid)
        win._current_folder = str(folder)
        win._lib_ctrl.current_folder = str(folder)
        win.model.catalog = win.catalog
        win.model.setPhotos(photos)
        win._open_photo(0)
        assert win.photo_page._current_path == paths[0]

        monkeypatch.setattr(
            QInputDialog, "getText",
            staticmethod(lambda *a, **k: ("z2.jpg", True)),
        )
        new_path = str(folder / "z2.jpg")
        win._rename_photo(paths[0])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            app.processEvents()
            if (
                win.model.photoCount() == 2
                and win.photo_page._current_path == new_path
            ):
                break
            time.sleep(0.01)
        assert win.pages.currentWidget() is win.photo_page
        assert win.photo_page._current_path == new_path
        assert os.path.isfile(new_path) and not os.path.exists(paths[0])
    finally:
        win.close()


def test_photo_page_fallback_after_delete_beyond_first_page(tmp_path):
    from app.catalog import Catalog
    from app.models import PhotoListModel
    from app.views.photo_page import PhotoPage
    from PIL import Image
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    cat = Catalog(tmp_path / "c.db", tmp_path / "s.db")
    folder = tmp_path / "lib"
    folder.mkdir()
    photos = []
    for i in range(5):
        p = folder / f"{i}.jpg"
        Image.new("RGB", (8, 8), (10, 20, 30)).save(p)
        _add(cat, p, folder=folder)
        photos.append({"path": str(p), "folder": str(folder), "name": p.name,
                       "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)})
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.catalog = cat
    model.setVirtualSource(lambda off, lim: photos[off:off + lim], len(photos), page_size=2)
    while model.canFetchMore():
        model.fetchMore()
    page = PhotoPage(model)
    page.resize(800, 600)
    page.show()
    app.processEvents()
    try:
        page.open(model.photoRows()[4])
        assert page._pos == 4 and page._current_path == photos[4]["path"]

        # удалили последнее фото в папке из 5 (первая страница новой модели — 2)
        remaining = photos[:4]
        model.setVirtualSource(
            lambda off, lim: remaining[off:off + lim], len(remaining), page_size=2
        )
        deadline = 0
        while page._pending_reset_pos is not None and deadline < 50:
            app.processEvents()
            deadline += 1
        assert page._current_path == remaining[3]["path"]
        assert page._pos == 3
    finally:
        page.close()
        page.deleteLater()


def test_duplicates_move_keeps_catalog_rows_and_emits_moved_signal(tmp_path):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])

    win = MainWindow(tmp_path / "data")
    try:
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        p = src / "a.jpg"
        p.write_bytes(b"x" * 10)
        _add(win.catalog, p, folder=src)
        win.catalog.add_root(str(tmp_path))
        win.catalog.replace_root_scan(str(tmp_path), {str(src): 1, str(dst): 1})

        win._open_duplicates()
        page = win._dup_page
        assert page is not None
        path_s = str(p)
        page._info = {
            path_s: {
                "path": path_s, "folder": str(src), "name": "a.jpg",
                "size": 10, "mtime": 1, "thumb": None,
                "width": 100, "height": 100, "exif_dt": None, "duration": 0,
            }
        }
        page._searched_once = False
        emitted_deleted = []
        page.photosDeleted.connect(emitted_deleted.append)
        page._on_feed_drop([path_s], str(dst))

        new_path = str(dst / "a.jpg")
        assert os.path.isfile(new_path) and not p.exists()
        # перенос не должен удалять строку перемещённого файла из каталога
        assert win.catalog.get_photo(new_path) is not None
        assert emitted_deleted == []
        assert "Перемещено файлов: 1" in win.statusBar().currentMessage()
    finally:
        win.close()


def test_search_after_typing_runs_after_one_debounce(tmp_path):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        calls: list = []
        win._search_ctrl.run_now = lambda text, *a, **k: calls.append(("now", text))  # type: ignore[method-assign]
        win._search_ctrl.schedule = lambda text, *a, **k: calls.append(("later", text))  # type: ignore[method-assign]
        win.search.setText("img")
        assert calls == []
        assert win._search_timer.isActive()
        win._search_timer.timeout.emit()
        assert calls == [("now", "img")]
        assert not win._search_timer.isActive()
    finally:
        win.close()


def test_duplicates_move_rolls_back_files_on_catalog_error(tmp_path):
    from app.catalog import Catalog
    from app.views.duplicates import DuplicatesPage
    from PySide6.QtWidgets import QApplication, QMessageBox

    QApplication.instance() or QApplication([])
    cat = Catalog(tmp_path / "c.db", tmp_path / "s.db")
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    p = src / "a.jpg"
    p.write_bytes(b"x" * 10)
    page = DuplicatesPage(cat, str(tmp_path / "thumbs"))
    page._info = {
        str(p): {
            "path": str(p), "folder": str(src), "name": "a.jpg",
            "size": 10, "mtime": 1, "thumb": None,
            "width": 100, "height": 100, "exif_dt": None, "duration": 0,
        }
    }
    warnings = []
    orig_warning = QMessageBox.warning
    orig_move = cat.move_photos
    QMessageBox.warning = lambda *a, **k: warnings.append(str(a[2]))  # type: ignore[method-assign]
    cat.move_photos = lambda moves: (_ for _ in ()).throw(RuntimeError("db locked"))  # type: ignore[method-assign]
    try:
        page._on_feed_drop([str(p)], str(dst))
    finally:
        cat.move_photos = orig_move  # type: ignore[method-assign]
        QMessageBox.warning = orig_warning  # type: ignore[method-assign]

    assert p.is_file() and p.read_bytes() == b"x" * 10
    assert not (dst / "a.jpg").exists()
    assert warnings, "должно быть предупреждение о возврате файлов"


def test_edited_export_does_not_reset_viewer_and_refreshes_on_return(tmp_path):
    import time

    from app.main_window import MainWindow
    from PIL import Image
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        folder = tmp_path / "lib"
        folder.mkdir()
        src = folder / "a.jpg"
        Image.new("RGB", (8, 8), (10, 20, 30)).save(src)
        _add(win.catalog, src, folder=folder)
        photo = {"path": str(src), "folder": str(folder), "name": "a.jpg",
                 "size": src.stat().st_size, "mtime": int(src.stat().st_mtime)}
        win._start_page_active = False
        win._user_navigated = True
        win.stack.setCurrentWidget(win.grid)
        win._current_folder = str(folder)
        win._lib_ctrl.current_folder = str(folder)
        win.catalog.add_root(str(folder))
        win.catalog.replace_root_scan(str(folder), {str(folder): 1})
        win.model.catalog = win.catalog
        win.model.setPhotos([photo])
        win._rebuild_tree()
        win._open_photo(0)
        assert win.pages.currentWidget() is win.photo_page

        edited = folder / "a_edited.jpg"
        Image.new("RGB", (8, 8), (200, 30, 30)).save(edited)
        win._on_photo_edited(str(edited))
        assert win._library_refresh_pending is True
        assert win.model.photoCount() == 1, "модель под открытым просмотрщиком не должна сбрасываться"

        win._back_to_library()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            app.processEvents()
            if win.model.photoCount() == 2:
                break
            time.sleep(0.01)
        assert win.model.photoCount() == 2
        assert str(edited) in win.model.paths()
        assert not win._library_refresh_pending
        item = next(it for it in win.tree._iter_items() if it.text(0) == "lib")
        assert item.text(1) == "(2)", "счётчик папки в дереве должен обновиться"
    finally:
        win.close()


def test_viewer_tag_and_rating_changes_defer_filtered_view_reload(tmp_path, monkeypatch):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        win.pages.setCurrentWidget(win.photo_page)

        # Tag-mode reload would reset the shared model beneath the viewer.
        win.tree._mode = "tag"
        tagged_calls = []
        monkeypatch.setattr(
            win._lib_ctrl,
            "load_tagged",
            lambda *args, **kwargs: tagged_calls.append(args),
        )
        monkeypatch.setattr(win, "_rebuild_tree", lambda: None)
        win._on_photo_tags_changed(str(tmp_path / "not-in-library.jpg"))
        assert tagged_calls == []
        assert win._library_refresh_pending

        # Rating-mode reload has the same hazard; refresh only after Back.
        win._library_refresh_pending = False
        win.tree._mode = "rating"
        rated_calls = []
        monkeypatch.setattr(
            win._lib_ctrl,
            "load_rated",
            lambda *args, **kwargs: rated_calls.append(args),
        )
        win._on_photo_rated()
        assert rated_calls == []
        assert win._library_refresh_pending
    finally:
        win.close()


def test_external_drop_ignores_unsupported_files(tmp_path):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        src = tmp_path / "src"
        target = tmp_path / "target"
        src.mkdir()
        target.mkdir()
        doc = src / "note.txt"
        doc.write_bytes(b"text")
        photo = src / "a.jpg"
        photo.write_bytes(b"x" * 10)

        win._on_files_dropped([str(doc)], str(target))
        assert doc.is_file() and not (target / "note.txt").exists()
        assert win.catalog.get_photo(str(target / "note.txt")) is None
        assert "Пропущено" in win.statusBar().currentMessage()

        win._on_files_dropped([str(doc), str(photo)], str(target))
        assert doc.is_file(), "неподдерживаемый файл не должен переноситься"
        assert (target / "a.jpg").is_file()
        assert win.catalog.get_photo(str(target / "a.jpg")) is not None
        assert win.catalog.get_photo(str(doc)) is None
    finally:
        win.close()


def test_short_cyrillic_search_is_case_insensitive(tmp_path):
    from app.catalog import Catalog

    cat = Catalog(tmp_path / "c.db", tmp_path / "s.db")
    img_dir = tmp_path / "images"
    folder = tmp_path / "Фото"
    img_dir.mkdir()
    folder.mkdir()
    a = img_dir / "Отпуск.jpg"
    b = folder / "a.jpg"
    c = img_dir / "100%_x.jpg"
    for p in (a, b, c):
        p.write_bytes(b"x")
    cat.upsert_photos([
        {"path": str(p), "folder": str(p.parent), "name": p.name,
         "size": 1, "mtime": 1}
        for p in (a, b, c)
    ])
    cat.apply_tags([str(a)], add=["Семья"])

    # короткие запросы (<3) идут через LIKE — регистр кириллицы должен сворачиваться
    assert [r["name"] for r in cat.search_photos("пу")] == ["Отпуск.jpg"]
    assert [r["name"] for r in cat.search_photos("ПУ")] == ["Отпуск.jpg"]
    assert [r["name"] for r in cat.search_photos("пУ")] == ["Отпуск.jpg"]
    assert [r["name"] for r in cat.search_photos("фо")] == ["a.jpg"]  # папка «Фото»
    assert [r["name"] for r in cat.search_photos("сем")] == ["Отпуск.jpg"]  # тег «Семья»
    assert [r["name"] for r in cat.search_photos("%_")] == ["100%_x.jpg"]


def test_folder_manager_removal_resets_untracked_current_folder(tmp_path, monkeypatch):
    from app.main_window import MainWindow
    from app.views.folder_manager import FolderManagerDialog
    from PySide6.QtWidgets import QApplication, QDialog

    QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        root = tmp_path / "lib"
        root.mkdir()
        win.catalog.add_root(str(root))
        win.catalog.replace_root_scan(str(root), {str(root): 1})
        win._start_page_active = False
        win._user_navigated = True
        win.stack.setCurrentWidget(win.grid)
        win._current_folder = str(root)
        win._search_ctrl.cache[("x", "name", False, 0)] = []

        def fake_exec(dlg):
            dlg.catalog.delete_root_content(str(root))
            dlg.catalog.remove_root(str(root))
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(FolderManagerDialog, "exec", fake_exec)
        win._open_folder_manager()
        assert win._current_folder is None
        assert win._panel_title.text() == "Все фото"
        assert win._search_ctrl.cache == {}
    finally:
        win.close()


def test_refresh_tags_preserves_selected_folder_in_tag_mode(tmp_path):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        folder = str(tmp_path / "lib" / "sub")
        win.tree._mode = "tag"
        win._current_folder = folder
        calls = []
        win._lib_ctrl.load_tagged = lambda *a, **k: calls.append(a)  # type: ignore[method-assign]
        win._refresh_tags()
        assert calls and calls[-1][0] == folder
    finally:
        win.close()


def test_scan_controller_does_not_mark_full_done_when_scan_not_started(tmp_path):
    from app import scan_settings
    from app.scan_controller import ScanController
    from PySide6.QtCore import QSettings

    class FakeCatalog:
        def list_roots(self):
            return [{"path": str(tmp_path / "photos"), "mode": "always"}]

    settings = QSettings(str(tmp_path / "t.ini"), QSettings.Format.IniFormat)
    calls = []
    ctrl = ScanController(
        settings, FakeCatalog(),
        lambda path, select=False, full=False: calls.append((path, full)) or False,
    )
    ctrl.scan_all(None)
    assert calls and calls[0][1] is True
    assert scan_settings.last_full_times(settings) == {}
