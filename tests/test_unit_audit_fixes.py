"""Регрессии аудита: FTS, миграции, хеши, кластеры, XMP, память, shutdown."""

import logging
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])

from app.backup_service import BackupService  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.duplicate_search import (  # noqa: E402
    MAX_SEMANTIC_FALLBACK,
    DuplicateSearchController,
    SearchConfig,
)
from app.imaging import write_xmp_sidecar  # noqa: E402
from app.library_loader import LibraryLoader  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from app.paths import _is_under  # noqa: E402
from app.storage_backend import LocalStorageBackend  # noqa: E402
from app.thumbnail_cache import ThumbnailManager  # noqa: E402


def test_fts_search_uses_index_not_silent_like_fallback(tmp_path, caplog):
    cat = Catalog(tmp_path / "c.db")
    cat.upsert_photos([
        {"path": "/p/sunset_beach.jpg", "folder": "/p", "name": "sunset_beach.jpg", "size": 10, "mtime": 1},
        {"path": "/p/forest.jpg", "folder": "/p", "name": "forest.jpg", "size": 10, "mtime": 1},
    ])
    with caplog.at_level(logging.WARNING, logger="app.repositories.photos"):
        rows = cat.search_photos("sunset")
    assert [r["path"] for r in rows] == ["/p/sunset_beach.jpg"]
    assert "FTS-поиск недоступен" not in caplog.text


def test_block_sha256_invalidated_when_file_changes(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    path = "/p/a.jpg"
    cat.hash_cache_put_many([(path, 10, 100, "sha-old", "dh-old", "block-old")])
    cat.hash_cache_put_many([(path, 11, 101, "sha-new", "dh-new", None)])
    conn = cat._conn()
    row = conn.execute(
        "SELECT sha256, block_sha256 FROM sim.file_hashes WHERE path=?", (path,)
    ).fetchone()
    conn.close()
    assert row["block_sha256"] is None
    assert row["sha256"] == "sha-new"


def test_add_column_reraises_real_sql_error(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    migration = next(m for m in cat._migrations() if m.version == 3)
    conn = cat._conn()
    conn.execute("DROP TABLE photos")  # только в тестовой копии БД
    with pytest.raises(sqlite3.OperationalError):
        migration.up(conn)
    conn.close()


def test_cluster_keeps_every_member_of_component(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    pairs = [("A", "B", 0.9, {}), ("B", "C", 0.9, {}), ("C", "D", 0.9, {})]
    groups = ctrl._cluster(pairs, [], SearchConfig())
    assert len(groups) == 1
    assert set(groups[0]) == {"A", "B", "C", "D"}


def test_storage_backend_rejects_absolute_and_relative_escape(tmp_path):
    backend = LocalStorageBackend(str(tmp_path / "store"))
    for key in ("../escape.txt", "/etc/passwd", "a/../../escape"):
        with pytest.raises(ValueError):
            backend._path(key)


def test_xmp_orientation_written_as_tiff_enum(tmp_path):
    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"stub")
    write_xmp_sidecar(str(photo), 90, True, False, (0.1, 0.2, 0.3, 0.4))
    text = (tmp_path / "a.jpg.xmp").read_text(encoding="utf-8")
    assert 'tiff:Orientation="6"' in text
    assert 'pds:flipH="true"' in text
    assert 'pds:crop="0.1,0.2,0.3,0.4"' in text


def test_thumbnail_pressure_uses_current_rss_with_hysteresis(monkeypatch):
    mgr = ThumbnailManager(64)
    if sys.platform == "linux":
        assert mgr.process_rss_mb() > 0
    values = iter([1600.0, 1600.0, 1300.0, 1600.0])
    monkeypatch.setattr(mgr, "process_rss_mb", lambda: next(values))
    assert mgr.check_memory_pressure() is True
    assert mgr.check_memory_pressure() is False  # без гистерезиса чистил бы снова
    assert mgr.check_memory_pressure() is False  # RSS упал — сбрасываем флаг
    assert mgr.check_memory_pressure() is True


def test_library_loader_refuses_new_jobs_after_stop():
    loader = LibraryLoader(object())
    loader.stop()
    assert loader.load_overview("name", False) is None


def test_backup_created_before_later_migrations(tmp_path):
    Catalog(tmp_path / "c.db")  # свежая БД: миграции 2..10 применяются сразу
    assert list((tmp_path / "backups").glob("catalog_*.db"))


def test_semantic_fallback_is_bounded(tmp_path, caplog):
    """Большой набор больше не пропускается — он идёт через ANN-кандидатов."""
    import numpy as np

    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    # недекодированные blob-ы должны просто игнорироваться, без падения
    broken = [{"path": f"/x/{i}.jpg", "embedding": b"x"} for i in range(5)]
    assert ctrl._stage_b_fallback_semantic(broken, set(), [], SearchConfig()) == []

    rng = np.random.default_rng(3)
    items = [
        {"path": f"/p/{i:05d}.jpg", "embedding": rng.normal(size=424).astype(np.float32)}
        for i in range(MAX_SEMANTIC_FALLBACK + 1)
    ]
    with caplog.at_level(logging.INFO, logger="app.duplicate_search"):
        result = ctrl._stage_b_fallback_semantic(items, set(), [], SearchConfig())
    assert result == []  # случайные векторы не похожи при пороге 0.85
    assert "ANN-кандидатов" in caplog.text


def test_rename_folder_updates_all_catalog_paths(tmp_path):
    data = tmp_path / "data"
    old = tmp_path / "old"
    (old / "sub").mkdir(parents=True)
    win = MainWindow(data)
    try:
        win.catalog.add_root(str(old))
        win.catalog.upsert_photos([
            {"path": str(old / "a.jpg"), "folder": str(old), "name": "a.jpg", "size": 1, "mtime": 1},
            {"path": str(old / "sub" / "b.jpg"), "folder": str(old / "sub"), "name": "b.jpg", "size": 1, "mtime": 1},
        ])
        win.catalog.replace_root_scan(str(old), {str(old): 1, str(old / "sub"): 1})
        win.catalog.save_folder_scan([(str(old), 123)])
        new = tmp_path / "new"
        old.rename(new)
        win.catalog.rename_folder(str(old), str(new))
        assert [r["path"] for r in win.catalog.list_roots()] == [str(new)]
        photos = win.catalog.get_photos_subtree(str(new))
        assert all(p["path"].startswith(str(new)) for p in photos)
        assert len(photos) == 2
        conn = win.catalog._conn()
        row = conn.execute("SELECT path FROM folder_scan").fetchone()
        conn.close()
        assert row[0] == str(new)
    finally:
        win.close()


def test_collapsed_task_queue_is_compact(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        panel = win._task_queue
        panel._expanded = False
        panel._toggle.setText("▸")
        panel._container.hide()
        panel._fit()
        win._position_task_queue()
        assert panel.width() < 300, f"свёрнутая панель слишком широкая: {panel.width()}"
        assert not panel.isExpanded()
    finally:
        win.close()


def test_current_folder_survives_restart(tmp_path):
    data = tmp_path / "data"
    photos = tmp_path / "photos"
    photos.mkdir()
    first = MainWindow(data)
    first.catalog.add_root(str(photos))
    first._current_folder = str(photos)  # closeEvent сохраняет это значение
    first.close()

    second = MainWindow(data)
    second.settings.setValue("view/startup_page", "last_folder")
    try:
        assert second._restored_folder == str(photos)
        second._startup_load()
        assert second._current_folder == str(photos)
    finally:
        second.close()


def test_dropped_folder_becomes_root_even_with_drop_target(tmp_path, monkeypatch):
    win = MainWindow(tmp_path / "data")
    added: list[str] = []
    monkeypatch.setattr(win, "_add_root", lambda p: added.append(p))
    try:
        folder = tmp_path / "external"
        folder.mkdir()
        # цель непуста — раньше каталог молча игнорировался
        win._on_files_dropped([str(folder)], target=str(tmp_path))
        assert added == [str(folder)]
    finally:
        win.close()


def test_folder_view_photos_grouped_under_sections(tmp_path):
    """Регрессия: фото под заголовком папки не должны перемешиваться с другими."""
    root = tmp_path / "root"
    (root / "alpha").mkdir(parents=True)
    (root / "beta").mkdir(parents=True)
    paths = [
        root / "a1.jpg", root / "c1.jpg",
        root / "alpha" / "b1.jpg", root / "alpha" / "d1.jpg",
        root / "beta" / "f1.jpg",
    ]
    for path in paths:
        path.write_bytes(b"x")

    cat = Catalog(tmp_path / "c.db")
    cat.add_root(str(root))
    cat.upsert_photos([
        {"path": str(p), "folder": str(p.parent), "name": p.name, "size": i, "mtime": i}
        for i, p in enumerate(paths)
    ])
    cat.prune_outside_roots()

    for sort in ("name", "date", "size"):
        sections = cat.folder_sections(str(root), sort, False)
        photos = cat.get_photos_subtree_page(str(root), sort, False, 0, 100)
        marks = sorted(sections)
        assert marks, f"секции не найдены для sort={sort}"
        # фото самой папки идут до первого заголовка
        assert all(p["folder"] == str(root) for p in photos[: marks[0]])
        for i, pos in enumerate(marks):
            end = marks[i + 1] if i + 1 < len(marks) else len(photos)
            section = sections[pos]
            for photo in photos[pos:end]:
                assert photo["folder"] == section["path"] or _is_under(
                    photo["folder"], section["path"]
                ), f"sort={sort}: {photo['name']} не принадлежит {section['name']}"


def test_backup_service_skips_overlapping_runs():
    class SlowCatalog:
        def __init__(self):
            self.calls = 0
            self.gate = threading.Event()

        def backup(self, keep=10):
            self.calls += 1
            self.gate.wait(3)
            return "backup.db"

    catalog = SlowCatalog()
    service = BackupService(catalog, interval_ms=600_000)
    service.backup_now()
    first = service._thread
    service.backup_now()
    assert service._thread is first
    catalog.gate.set()
    service.wait()
    assert catalog.calls == 1
