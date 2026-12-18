"""Регрессия: цифры 0–9 ставят оценку (просмотрщик/библиотека),
плюс иконки у пунктов контекстного меню.
"""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.coordinators_keys import KeyShortcutsMixin  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

app = QApplication.instance() or QApplication([])


class _DummyPages:
    def __init__(self):
        self.current = object()

    def currentWidget(self):
        return self.current


class _PhotoPage:
    def __init__(self, calls):
        self._calls = calls

    def _on_star_clicked(self, stars):
        self._calls.append(("viewer", stars))


class _Host(KeyShortcutsMixin):
    def __init__(self):
        self.tree = None
        self.grid = None
        self.model = None
        self.pages = _DummyPages()
        self.photo_page = None
        self._dup_page = None
        self.calls = []

    def _key_in_editor(self):
        return False

    def _dup_is_active(self):
        return self._dup_page is not None

    def _rate_selected(self, stars):
        self.calls.append(("library", stars))


def test_digit_shortcuts_installed(tmp_path):
    win = MainWindow(tmp_path / "data")
    try:
        keys = {s.key().toString() for s in win._key_shortcuts}
        for d in range(10):
            assert str(d) in keys
    finally:
        win.close()


def test_digit_rates_in_viewer():
    host = _Host()
    host.photo_page = _PhotoPage(host.calls)
    host.pages.current = host.photo_page
    host._key_rate(7)
    assert host.calls == [("viewer", 7)]


def test_digit_rates_in_library():
    host = _Host()
    host.pages.current = object()  # любая не-просмотрщиковская страница
    host._key_rate(3)
    assert host.calls == [("library", 3)]


def test_digit_zero_clears_rating():
    host = _Host()
    host.pages.current = object()
    host._key_rate(0)
    assert host.calls == [("library", 0)]


def test_digit_ignored_in_editor():
    host = _Host()
    host._key_in_editor = lambda: True
    host._key_rate(5)
    assert host.calls == []


def test_digit_ignored_in_duplicates():
    host = _Host()
    host._dup_page = object()
    host.pages.current = host._dup_page
    host._key_rate(5)
    assert host.calls == []


def test_digit_out_of_range_ignored():
    host = _Host()
    host.pages.current = object()
    host._key_rate(11)
    host._key_rate(-1)
    host._key_rate("x")
    host._key_rate(None)
    assert host.calls == []


def test_context_menu_actions_have_icons():
    from app.ui.context_menus import ContextMenuFactory

    menu = QMenu()
    actions = [
        ContextMenuFactory.add_open_folder(menu, lambda: None),
        ContextMenuFactory.add_open_in_explorer(menu, "/tmp/x.jpg"),
        ContextMenuFactory.add_open(menu, lambda: None),
        ContextMenuFactory.add_tags(menu, lambda: None),
        ContextMenuFactory.add_rename(menu, lambda: None),
        ContextMenuFactory.add_move_to(menu, lambda: None),
        ContextMenuFactory.add_properties(menu, lambda: None),
        ContextMenuFactory.add_delete(menu, lambda: None),
        ContextMenuFactory.add_delete_folder(menu, lambda: None),
        ContextMenuFactory.add_remove_root(menu, lambda: None),
        ContextMenuFactory.add_scan(menu, lambda: None),
        ContextMenuFactory.add_compare(menu, lambda: None),
        ContextMenuFactory.add_show_in_library(menu, lambda: None),
    ]
    for act in actions:
        assert not act.icon().isNull(), f"нет иконки у «{act.text()}»"
    sub = ContextMenuFactory.add_rating(menu, lambda s: None)
    assert not sub.menuAction().icon().isNull(), "нет иконки у подменю «Оценка»"
