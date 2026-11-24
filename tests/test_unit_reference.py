"""Регрессия: эталон группы не должен зависеть от порядка файлов."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.duplicates_controller import DuplicatesController  # noqa: E402
from app.views.duplicates import _ROLE_PATH, DuplicatesPage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


class _Host:
    _ref_rule = "newest"
    current_folder = None

    def __init__(self, paths):
        self._info = {p: {"mtime": 100} for p in paths}

    def _mtime_of(self, path):
        return self._info.get(path, {}).get("mtime", 0)


def test_reference_is_stable_for_equal_mtimes():
    paths = ["/a/orig.jpg", "/b/copy.jpg"]
    for cls in (DuplicatesController, DuplicatesPage):
        assert cls._rule_reference(_Host(paths), paths) == "/b/copy.jpg"
        assert cls._rule_reference(_Host(paths[::-1]), paths[::-1]) == "/b/copy.jpg"


def test_reference_prefers_newer_file():
    paths = ["/a/old.jpg", "/b/new.jpg"]
    host = _Host(paths)
    host._info["/b/new.jpg"]["mtime"] = 200
    for cls in (DuplicatesController, DuplicatesPage):
        assert cls._rule_reference(host, paths) == "/b/new.jpg"


class _Tree:
    def __init__(self, paths):
        from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem

        self._widget = QTreeWidget()
        item = QTreeWidgetItem(["group"])
        item.setData(0, _ROLE_PATH, paths)
        self._widget.addTopLevelItem(item)
        self._widget.setCurrentItem(item)

    def currentItem(self):
        return self._widget.currentItem()


class _MarkHost(_Host):
    def __init__(self, paths, checked):
        super().__init__(paths)
        self._checked = set(checked)
        self._tree = _Tree(paths)
        self._synced = False

    def _active_groups_tree(self):
        return self._tree

    def _rule_reference(self, paths):
        return DuplicatesPage._rule_reference(self, paths)

    def _reference_of(self, paths, similar=None):
        if similar is None:
            similar = False
        return DuplicatesPage._reference_of(self, paths, similar)

    def _sync_grid_selection(self):
        self._synced = True

    def _update_delete_btn(self):
        pass


def test_mark_all_replaces_selection_with_group_without_reference():
    paths = ["/a/orig.jpg", "/b/copy.jpg"]
    host = _MarkHost(paths, checked=["/a/orig.jpg"])
    # роль _ROLE_PATH в продакшене — Qt.UserRole; тестовая заглушка использует
    # то же число, что и _GroupsTree.
    DuplicatesPage._mark_all_in_group(host)
    assert host._checked == {"/a/orig.jpg"}
    assert host._synced
