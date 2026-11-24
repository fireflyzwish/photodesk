"""Регрессия: навигация стрелками по дереву групп дубликатов."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.coordinators_keys import KeyShortcutsMixin  # noqa: E402
from PySide6.QtWidgets import QApplication, QTreeWidget, QTreeWidgetItem  # noqa: E402

app = QApplication.instance() or QApplication([])


class _Stack:
    def currentIndex(self):
        return 0


class _Page:
    def __init__(self, tree):
        self._stack = _Stack()
        self._tree = tree

    def _active_groups_tree(self):
        return self._tree


class _Host(KeyShortcutsMixin):
    def __init__(self, page):
        self._dup_page = page

    def _key_in_editor(self):
        return False

    def _dup_is_active(self):
        return True


def test_arrow_navigation_uses_tree_widget_api():
    tree = QTreeWidget()
    for i in range(3):
        tree.addTopLevelItem(QTreeWidgetItem([f"group {i}"]))

    host = _Host(_Page(tree))
    host._key_navigate(1)
    assert tree.indexFromItem(tree.currentItem()).row() == 0
    host._key_navigate(1)
    assert tree.indexFromItem(tree.currentItem()).row() == 1
    host._key_navigate(-1)
    assert tree.indexFromItem(tree.currentItem()).row() == 0
    host._key_navigate(-1)
    assert tree.currentItem() is tree.topLevelItem(0)

    # without selection the first arrow picks a valid edge
    tree.setCurrentItem(None)
    host._key_navigate(1)
    assert tree.indexFromItem(tree.currentItem()).row() == 0
    tree.setCurrentItem(None)
    host._key_navigate(-1)
    assert tree.indexFromItem(tree.currentItem()).row() == 2
