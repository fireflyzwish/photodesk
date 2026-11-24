"""Регрессии: направление сортировки по размеру/дате и смена размера эскизов."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def _catalog(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    cat = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    cat.upsert_photos([
        {"path": str(folder / "small.jpg"), "folder": str(folder), "name": "small.jpg",
         "size": 10, "mtime": 1},
        {"path": str(folder / "big.jpg"), "folder": str(folder), "name": "big.jpg",
         "size": 100, "mtime": 2},
        {"path": str(folder / "mid.jpg"), "folder": str(folder), "name": "mid.jpg",
         "size": 50, "mtime": 3},
    ])
    return cat, folder


def test_size_sort_direction_is_consistent(tmp_path):
    cat, folder = _catalog(tmp_path)
    expected_asc = ["small.jpg", "mid.jpg", "big.jpg"]
    expected_desc = list(reversed(expected_asc))
    for fn, args in (
        (cat.get_photos, (str(folder),)),
        (cat.search_photos, ("",)),
    ):
        asc = [r["name"] for r in fn(*args, sort="size", reverse=False)]
        desc = [r["name"] for r in fn(*args, sort="size", reverse=True)]
        assert asc == expected_asc, (fn.__name__, asc)
        assert desc == expected_desc, (fn.__name__, desc)
    desc_ext = [r["name"] for r in cat.get_photos_by_ext({"jpg"}, "size", True)]
    assert desc_ext == expected_desc


def test_by_ext_limit_uses_correct_global_order(tmp_path):
    """Ошибка проявлялась только на большом числе файлов с LIMIT."""
    folder = tmp_path / "many"
    folder.mkdir()
    cat = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    rows = [
        {"path": str(folder / f"{i:03d}.jpg"), "folder": str(folder),
         "name": f"{i:03d}.jpg", "size": i + 1, "mtime": i + 1}
        for i in range(40)
    ]
    cat.upsert_photos(rows)
    asc = [r["name"] for r in cat.get_photos_by_ext({"jpg"}, "size", False, limit=3)]
    desc = [r["name"] for r in cat.get_photos_by_ext({"jpg"}, "size", True, limit=3)]
    assert asc == ["000.jpg", "001.jpg", "002.jpg"]
    assert desc == ["039.jpg", "038.jpg", "037.jpg"]


def test_date_sort_direction_is_consistent(tmp_path):
    cat, folder = _catalog(tmp_path)
    # mtime: 1 (small), 2 (big), 3 (mid)
    expected_asc = ["small.jpg", "big.jpg", "mid.jpg"]
    for fn, args in ((cat.get_photos, (str(folder),)), (cat.search_photos, ("",))):
        asc = [r["name"] for r in fn(*args, sort="date", reverse=False)]
        desc = [r["name"] for r in fn(*args, sort="date", reverse=True)]
        assert asc == expected_asc, (fn.__name__, asc)
        assert desc == list(reversed(expected_asc)), (fn.__name__, desc)


def test_thumb_size_menu_changes_card_size(tmp_path):
    win = MainWindow(tmp_path / "data")
    win.resize(1100, 720)
    win.show()
    try:
        photos = [
            {"path": f"/x/{i}.jpg", "folder": "/x", "name": f"{i}.jpg",
             "size": 1, "mtime": 1, "thumb": None}
            for i in range(20)
        ]
        win.model.setPhotos(photos)
        app.processEvents()
        before = win.grid.sizeHintForRow(0)
        win._set_thumb_size("large")
        app.processEvents()
        assert win._thumb_size_key == "large"
        assert win.model.thumb_size == 400
        assert win.grid._delegate._card_key == "large"
        assert win.grid.sizeHintForRow(0) > before
        assert str(win.settings.value("thumb_size")) == "large"
    finally:
        win.close()
