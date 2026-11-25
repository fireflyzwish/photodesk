"""Регрессия: F2 переименовывает фото/папку в активном виде."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.coordinators_keys import KeyShortcutsMixin  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from app.models import ROW_PHOTO, PhotoListModel  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QStandardItem, QStandardItemModel  # noqa: E402
from PySide6.QtWidgets import QApplication, QTreeWidget, QTreeWidgetItem  # noqa: E402

app = QApplication.instance() or QApplication([])
PATH_ROLE = int(Qt.ItemDataRole.UserRole)


class _DummyPage:
    def __init__(self):
        self.current = object()

    def currentWidget(self):
        return self.current


class _Host(KeyShortcutsMixin):
    def __init__(self):
        self.tree = None
        self.grid = None
        self.model = None
        self.pages = _DummyPage()
        self.photo_page = None
        self._dup_page = None
        self.calls = []

    def _key_in_editor(self):
        return False

    def _dup_is_active(self):
        return self._dup_page is not None

    def _rename_photo(self, path):
        self.calls.append(("photo", path))

    def _rename_folder(self, path):
        self.calls.append(("folder", path))


def _grid_host(path):
    host = _Host()
    model = QStandardItemModel()
    item = QStandardItem("photo")
    item.setData(path, PhotoListModel.PathRole)
    item.setData(ROW_PHOTO, PhotoListModel.RowKindRole)
    model.appendRow(item)
    host.model = model

    class _Grid:
        def currentIndex(self):
            return model.index(0, 0)

    host.grid = _Grid()
    return host


def test_f2_shortcut_installed(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        keys = {s.key().toString() for s in win._key_shortcuts}
        assert "F2" in keys
    finally:
        win.close()


def test_f2_renames_folder_when_tree_has_focus(tmp_path):
    folder = tmp_path / "some-folder"
    folder.mkdir()
    host = _Host()
    tree = QTreeWidget()
    item = QTreeWidgetItem(["folder"])
    item.setData(0, PATH_ROLE, str(folder))
    tree.addTopLevelItem(item)
    tree.setCurrentItem(item)
    tree.show()
    tree.setFocus()
    app.processEvents()
    host.tree = tree
    host._key_rename()
    assert host.calls == [("folder", str(folder))]


def test_f2_renames_photo_from_library_grid():
    host = _grid_host("/tmp/photos/a.jpg")
    host._key_rename()
    assert host.calls == [("photo", "/tmp/photos/a.jpg")]


def test_f2_ignored_in_editor():
    host = _grid_host("/tmp/photos/a.jpg")
    host._key_in_editor = lambda: True
    host._key_rename()
    assert host.calls == []


def test_f2_in_duplicates_renames_selected_group_photo():
    host = _grid_host("/tmp/photos/a.jpg")
    rebuilt = []

    class _Page:
        def __init__(self):
            self._stack = type("S", (), {"currentIndex": lambda self: 0})()
            self._grid = host.grid
            self._grid_model = host.model

        def _rebuild_feed(self):
            rebuilt.append(True)

    host._dup_page = _Page()
    host._key_rename()
    assert host.calls == [("photo", "/tmp/photos/a.jpg")]
    assert rebuilt == [True]
