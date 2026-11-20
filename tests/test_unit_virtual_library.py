"""Регрессии виртуальной библиотеки: страницы БД, секции, гонки поиска (P0-2..P0-4)."""
import shutil
import time

import pytest
from app.catalog import Catalog
from app.main_window import MainWindow
from PySide6.QtWidgets import QApplication

_APP = None


@pytest.fixture(autouse=True)
def _qapp():
    global _APP
    if QApplication.instance() is None:
        _APP = QApplication([])


def _photos(root: str, n: int = 50) -> list[dict]:
    rows = []
    for i in range(n):
        folder = f"{root}/sub{i // 10}"
        name = f"img_{i:03d}.jpg"
        rows.append({
            "path": f"{folder}/{name}",
            "folder": folder,
            "name": name,
            "size": 100 + i,
            "mtime": 1_700_000_000 + i,
        })
    return rows


def _pump(seconds: float) -> None:
    app = QApplication.instance() or QApplication([])
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def test_subtree_pages_match_full_result(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    rows = _photos("/root")
    cat.upsert_photos(rows)

    full = cat.get_photos_subtree("/root")
    assert len(full) == len(rows)
    first = cat.get_photos_subtree_page("/root", "name", False, 0, 10)
    second = cat.get_photos_subtree_page("/root", "name", False, 10, 10)
    assert [p["path"] for p in first + second] == [p["path"] for p in full[:20]]
    assert cat.count_photos_subtree("/root") == 50

    positions = cat.subtree_first_positions("/root", "name", False)
    expected: dict[str, int] = {}
    for i, photo in enumerate(full):
        expected.setdefault(photo["folder"], i)
    assert positions == expected

    sections = cat.folder_sections("/root", "name", False)
    assert len(sections) == 5
    assert all("count" in s and "name" in s for s in sections.values())


def test_folder_view_uses_virtual_source_and_loads_one_page(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.upsert_photos(_photos("/root"))
        win.model._page_size = 10
        win._lib_ctrl.page_size = 10
        win._on_folder_selected("/root")
        for _ in range(200):
            _pump(0.02)
            if win.model.totalCount() == 50:
                break
        assert win.model.totalCount() == 50
        assert win.model.photoCount() == 10
        assert win.model._source_list is None
        assert len(win.model._sections) == 5

        win.model.fetchMore()
        assert win.model.photoCount() == 10  # загрузка асинхронная
        _pump(0.5)
        assert win.model.photoCount() == 20
        _pump(0.3)
        assert win.model.photoCount() == 20  # без самоперезапуска
    finally:
        win.close()


def test_stale_overview_does_not_replace_folder_view(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.upsert_photos(_photos("/root"))
        win._lib_ctrl.page_size = 10
        win._on_folder_selected("/root")
        win._load_overview()  # пользователь сразу ушёл
        _pump(1.0)
        assert win._current_folder is None
        assert win._panel_title.text() == "Все фото"
        assert win.model._source_list is not None  # обзор — обычный список
    finally:
        win.close()


def test_search_uses_sort_and_cancel_discards_stale_result(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.upsert_photos(_photos("/root"))
        win._set_sort("name")
        win._set_sort_dir(False)
        win.search.setText("img")
        win._flush_search()
        _pump(0.6)
        asc = [p["name"] for p in win.model.photoList()[:3]]

        win._set_sort_dir(True)
        _pump(0.6)
        desc = [p["name"] for p in win.model.photoList()[:3]]
        assert asc != desc
        assert desc == sorted(desc, reverse=True)

        # очистка поля не должна показывать старый результат поиска
        win.search.blockSignals(True)
        win.search.setText("")
        win.search.blockSignals(False)
        win._search_text = ""
        win._flush_search()
        _pump(0.6)
        assert win._panel_title.text() == "Все фото"
        assert win._search_text == ""
    finally:
        win.close()


def test_failed_catalog_write_rolls_back_moved_files(tmp_path):
    from PySide6.QtWidgets import QMessageBox

    win = MainWindow(tmp_path / "data")
    try:
        src_dir = tmp_path / "src"
        dst_dir = tmp_path / "dst"
        src_dir.mkdir()
        dst_dir.mkdir()
        src = src_dir / "a.jpg"
        src.write_bytes(b"photo")
        dst = dst_dir / "a.jpg"
        shutil.move(str(src), str(dst))

        photo = {
            "path": str(src),
            "folder": str(src_dir),
            "name": "a.jpg",
            "size": 5,
            "mtime": 1,
        }
        win.catalog.upsert_photos([photo])

        warnings: list[str] = []
        orig_warning = QMessageBox.warning
        QMessageBox.warning = lambda *a, **k: warnings.append(str(a[2]))  # type: ignore[method-assign]
        orig = win.catalog.move_photos
        win.catalog.move_photos = lambda moves: (_ for _ in ()).throw(  # type: ignore[method-assign]
            RuntimeError("db locked")
        )
        try:
            ok = win._commit_file_moves([(str(src), str(dst))])
        finally:
            win.catalog.move_photos = orig  # type: ignore[method-assign]
            QMessageBox.warning = orig_warning  # type: ignore[method-assign]

        assert ok is False
        assert src.exists() and not dst.exists()
        assert src.read_bytes() == b"photo"
        assert win.catalog.get_photo(str(src)) is not None
        assert warnings
    finally:
        win.close()


def test_successful_catalog_write_updates_paths(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        src_dir = tmp_path / "src"
        dst_dir = tmp_path / "dst"
        src_dir.mkdir()
        dst_dir.mkdir()
        src = src_dir / "b.jpg"
        src.write_bytes(b"photo")
        dst = dst_dir / "b.jpg"
        shutil.move(str(src), str(dst))

        win.catalog.upsert_photos([{
            "path": str(src),
            "folder": str(src_dir),
            "name": "b.jpg",
            "size": 5,
            "mtime": 1,
        }])
        assert win._commit_file_moves([(str(src), str(dst))]) is True
        assert win.catalog.get_photo(str(dst)) is not None
        assert win.catalog.get_photo(str(src)) is None
    finally:
        win.close()


def test_move_selected_does_not_drop_catalog_row_on_db_failure(tmp_path, monkeypatch):
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    win = MainWindow(tmp_path / "data")
    try:
        src_dir = tmp_path / "src"
        dst_dir = tmp_path / "dst"
        src_dir.mkdir()
        dst_dir.mkdir()
        src = src_dir / "c.jpg"
        src.write_bytes(b"photo")

        photo = {
            "path": str(src),
            "folder": str(src_dir),
            "name": "c.jpg",
            "size": 5,
            "mtime": 1,
        }
        win.catalog.upsert_photos([photo])
        win.model.setPhotos([photo])
        win.grid.selectionModel().select(
            win.model.index(0, 0), QItemSelectionModel.SelectionFlag.Select
        )

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(dst_dir))
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
        monkeypatch.setattr(
            win.catalog,
            "move_photos",
            lambda moves: (_ for _ in ()).throw(RuntimeError("db locked")),
        )

        win._move_selected_to_folder()

        # файл вернулся, строка каталога не потеряна (прежний код удалял её)
        assert src.exists() and not (dst_dir / "c.jpg").exists()
        assert win.catalog.get_photo(str(src)) is not None
    finally:
        win.close()


def test_hash_service_stops_on_atexit(tmp_path):
    from app.catalog import Catalog
    from app.hashservice import HashService, _shutdown_all_services

    service = HashService(Catalog(tmp_path / "c.db"))
    service.start()
    _shutdown_all_services()
    assert not service.running
