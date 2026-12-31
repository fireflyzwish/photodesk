"""Кэш ORB-признаков: удаление для удалённых/перемещённых фото и очистка."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
from app.catalog import Catalog
from app.features import (
    FeatureStore,
    _legacy_cache_name,
    clear_feature_cache,
    feature_cache_file,
    remove_feature_cache_for_path,
)
from PIL import Image
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])


def _make_feature_file(cache_dir: str, path: str, size: int, mtime: int) -> Path:
    fn = Path(feature_cache_file(cache_dir, path, size, mtime))
    fn.parent.mkdir(parents=True, exist_ok=True)
    fn.write_bytes(b"fake-npz")
    return fn


def _seed_photo(catalog: Catalog, folder: Path, name: str = "a.jpg"):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    Image.new("RGB", (16, 16), (10, 20, 30)).save(p)
    st = p.stat()
    catalog.upsert_photos([{
        "path": str(p), "folder": str(folder), "name": p.name,
        "size": st.st_size, "mtime": int(st.st_mtime),
    }])
    return p, st.st_size, int(st.st_mtime)


def test_feature_store_removes_all_versions_and_clears(tmp_path, monkeypatch):
    cache = tmp_path / "features"
    store = FeatureStore(str(cache))

    def fake_extract(_path):
        return (
            np.zeros((2, 2), np.float32),
            np.zeros((2, 32), np.uint8),
            np.ones(512, np.float32),
        )

    monkeypatch.setattr("app.features.extract", fake_extract)
    path = str(tmp_path / "a.jpg")
    assert store.prepare(path, 100, 111)
    assert store.prepare(path, 200, 222)
    files = sorted(cache.rglob("*.npz"))
    assert len(files) == 2
    assert all(p.name.startswith(store._file_for(path, 1, 1).rsplit("/", 1)[-1].split("_")[0] + "_") for p in files)

    removed, freed = store.remove(path)
    assert removed == 2 and freed > 0
    assert list(cache.rglob("*.npz")) == []
    assert path not in store.hists and path not in store._lru

    # Совместимость со старым именем файла кэша.
    legacy_name = _legacy_cache_name(path, 100, 111)
    legacy = cache / legacy_name
    legacy.write_bytes(b"old")
    removed, _ = remove_feature_cache_for_path(str(cache), path, 100, 111)
    assert removed == 1 and not legacy.exists()

    # Полная очистка не трогает посторонние файлы и убирает временные.
    (cache / "keep.txt").write_bytes(b"keep")
    (cache / "x.npz.1.2.tmp").write_bytes(b"tmp")
    _make_feature_file(str(cache), str(tmp_path / "b.jpg"), 10, 20)
    removed, freed = clear_feature_cache(str(cache))
    assert removed == 2 and freed > 0
    assert not list(cache.rglob("*.npz"))
    assert not (cache / "x.npz.1.2.tmp").exists()
    assert (cache / "keep.txt").is_file()


def test_delete_photo_removes_feature_cache(tmp_path):
    sim = tmp_path / "similarity" / "similarity.db"
    cat = Catalog(tmp_path / "catalog.db", sim)
    p, size, mtime = _seed_photo(cat, tmp_path / "lib")
    first = _make_feature_file(cat.features_dir, str(p), size, mtime)
    # Старая версия того же пути тоже должна удалиться.
    old_version = _make_feature_file(cat.features_dir, str(p), 1, 1)
    other = _make_feature_file(cat.features_dir, str(tmp_path / "other.jpg"), 5, 6)
    cat.remove_photo(str(p))
    assert not first.exists()
    assert not old_version.exists()
    assert other.exists(), "чужие файлы кэша не должны удаляться"


def test_remove_photos_and_scan_cleanup_feature_cache(tmp_path):
    sim = tmp_path / "similarity" / "similarity.db"
    cat = Catalog(tmp_path / "catalog.db", sim)
    folder = tmp_path / "lib"
    a, sa, ma = _seed_photo(cat, folder, "a.jpg")
    b, sb, mb = _seed_photo(cat, folder, "b.jpg")
    files = [
        _make_feature_file(cat.features_dir, str(a), sa, ma),
        _make_feature_file(cat.features_dir, str(b), sb, mb),
    ]
    cat.remove_missing_photos(str(folder), {str(a)})
    assert not files[1].exists() and files[0].exists()

    cat.remove_photos([str(a)])
    assert not files[0].exists()


def test_move_and_rename_cleanup_feature_cache(tmp_path):
    sim = tmp_path / "similarity" / "similarity.db"
    cat = Catalog(tmp_path / "catalog.db", sim)
    folder = tmp_path / "lib"
    p, size, mtime = _seed_photo(cat, folder, "a.jpg")
    cache_file = _make_feature_file(cat.features_dir, str(p), size, mtime)
    new_path = folder / "b.jpg"
    os.rename(p, new_path)
    cat.move_photos([(str(p), str(new_path))])
    assert not cache_file.exists(), "после переноса старый кэш должен удалиться"

    # Переименование папки: кэш старых путей очищается.
    p2 = new_path
    cache2 = _make_feature_file(cat.features_dir, str(p2), size, mtime)
    renamed_dir = tmp_path / "renamed"
    os.rename(folder, renamed_dir)
    cat.rename_folder(str(folder), str(renamed_dir))
    assert not cache2.exists()


def test_delete_folder_content_cleans_feature_cache(tmp_path):
    sim = tmp_path / "similarity" / "similarity.db"
    cat = Catalog(tmp_path / "catalog.db", sim)
    p, size, mtime = _seed_photo(cat, tmp_path / "lib")
    cache_file = _make_feature_file(cat.features_dir, str(p), size, mtime)
    cat.delete_root_content(str(tmp_path / "lib"))
    assert not cache_file.exists()


def test_clear_feature_cache_button_clears_only_features(tmp_path, monkeypatch):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QMessageBox, QPushButton

    win = MainWindow(tmp_path / "data")
    try:
        features = Path(win.catalog.features_dir)
        features.mkdir(parents=True, exist_ok=True)
        npz = features / "abc.npz"
        npz.write_bytes(b"x" * 100)
        thumb = Path(win.thumbs_dir) / "keep_thumb.jpg"
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"thumb")

        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        shown: list[str] = []
        monkeypatch.setattr(
            QMessageBox, "information", lambda *a, **k: shown.append(str(a[2]))
        )
        win._clear_feature_cache()
        assert not npz.exists()
        assert thumb.is_file(), "очистка признаков не должна трогать миниатюры"
        assert shown and "файлов" in shown[-1]

        # Кнопка действительно есть в диалоге настроек.
        from PySide6.QtWidgets import QDialog

        found: list[bool] = []

        def fake_exec(dialog):
            btn = dialog.findChild(QPushButton, "clearFeatureCacheBtn")
            found.append(btn is not None and btn.text() != "")
            return QDialog.DialogCode.Rejected

        monkeypatch.setattr(QDialog, "exec", fake_exec)
        win._open_settings()
        assert found == [True]
    finally:
        win.close()
