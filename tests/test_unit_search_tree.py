"""Поиск по имени: пауза 2 с и динамический фильтр дерева папок."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main_window import MainWindow  # noqa: E402
from app.search_controller import SEARCH_DEBOUNCE_MS  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def _file(path: Path, folder: Path, name: str):
    return {
        "path": str(path), "folder": str(folder), "name": name,
        "size": 1, "mtime": 1,
    }


def test_search_debounce_is_two_seconds(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        assert SEARCH_DEBOUNCE_MS == 2000
        assert win._search_timer.interval() == 2000
        assert win._search_ctrl._timer.interval() == 2000
    finally:
        win.close()


def test_folder_tree_shows_only_search_folders(tmp_path):
    root = tmp_path / "photos"
    match = root / "match"
    other = root / "other"
    match.mkdir(parents=True)
    other.mkdir(parents=True)
    for folder, name in ((root, "root.jpg"), (match, "a.jpg"), (other, "b.jpg")):
        (folder / name).write_bytes(b"x")

    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root))
        win.catalog.upsert_photos([
            _file(root / "root.jpg", root, "root.jpg"),
            _file(match / "a.jpg", match, "a.jpg"),
            _file(other / "b.jpg", other, "b.jpg"),
        ])
        win._current_folder = None

        win._search_text = "a"
        win._search_folders = {str(match)}
        win._search_match_counts = {str(match): 1}
        win._rebuild_tree()
        root_item = win.tree.find_item_by_path(str(root))[0]
        assert root_item is not None
        root_item.setExpanded(True)
        app.processEvents()
        assert win.tree.find_item_by_path(str(match))[0] is not None
        assert win.tree.find_item_by_path(str(other))[0] is None

        win._search_text = ""
        win._search_folders = set()
        win._search_match_counts = {}
        win._rebuild_tree()
        root_item = win.tree.find_item_by_path(str(root))[0]
        assert root_item is not None
        root_item.setExpanded(True)
        app.processEvents()
        assert win.tree.find_item_by_path(str(other))[0] is not None
    finally:
        win.close()
