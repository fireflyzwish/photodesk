"""Единая фабрика контекстных меню для PhotoDesk.

Централизует создание меню, гарантирует единый стиль и безопасный exec().
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable

from app import theme
from app.i18n import t
from PySide6.QtCore import QPoint
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QWidget

# qfluentwidgets — необязательная зависимость для этого модуля (тесты, headless):
# без него просто рисуем меню без иконок.
try:
    from qfluentwidgets import FluentIcon
    from qfluentwidgets import Theme as _FluentTheme
except Exception:  # pragma: no cover — окружение без qfluentwidgets
    FluentIcon = None
    _FluentTheme = None

# сохраняем оригинальный exec: тесты/интеграции могут подменять QMenu.exec
_ORIGINAL_QMENU_EXEC = QMenu.exec


def _fluent_icon(name: str) -> QIcon:
    """Иконка Fluent по имени (тёмная тема → белый глиф).

    При любой неудаче (нет qfluentwidgets, неизвестное имя) возвращает
    пустой QIcon — меню просто останется без иконки.
    """
    if FluentIcon is None or _FluentTheme is None:
        return QIcon()
    try:
        return getattr(FluentIcon, name).icon(_FluentTheme.DARK)
    except Exception:
        return QIcon()


# ──────────────────────────────────────────────────────────────────────
# Внутренние утилиты
# ──────────────────────────────────────────────────────────────────────

def _apply_menu_style(menu: QMenu) -> None:
    """Применить единую стилизацию меню под тёмную тему."""
    pal = theme.current()
    menu.setStyleSheet(f"""
        QMenu {{
            background: {pal['card_bg']};
            border: 1px solid {pal['card_border']};
            border-radius: 6px;
            padding: 4px;
        }}
        QMenu::item {{
            padding: 6px 24px 6px 24px;
            border-radius: 4px;
        }}
        QMenu::item:selected {{
            background: {pal['menu_hover']};
        }}
        QMenu::separator {{
            height: 1px;
            background: {pal['card_border']};
            margin: 4px 8px;
        }}
        QMenu::icon {{
            padding-left: 8px;
        }}
    """)


def _safe_exec(menu: QMenu, pos: QPoint, at_action: QAction | None = None) -> QAction | None:
    """Безопасный вызов exec() с учётом API PySide6 ≥ 6.4.

    В PySide6 подмена ``QMenu.exec`` на уровне класса не видна при вызове
    ``menu.exec(...)`` (shiboken отдаёт исходный метод), поэтому при
    monkeypatch (тесты, платформенные заглушки) вызываем атрибут класса явно.
    """
    try:
        if QMenu.exec is not _ORIGINAL_QMENU_EXEC:
            try:
                chosen = QMenu.exec(menu, pos, at_action)
            except TypeError:
                chosen = QMenu.exec(menu, pos)
            # подменённый exec (тесты/заглушки) не выполняет пункт сам —
            # эмулируем штатное поведение реального меню
            if chosen is not None:
                chosen.trigger()
            return chosen
        # PySide 6.4+: exec(pos, at_action)
        return menu.exec(pos, at_action)
    except TypeError:
        # Fallback для старых версий: exec_()
        return menu.exec_(pos)


def _open_in_explorer(path: str) -> bool:
    """Открыть папку/файл в системном файловом менеджере (кросс-платформенно)."""
    path = os.path.normpath(path)
    try:
        if sys.platform == "win32":
            # Windows: explorer /select, для файлов, просто папку — для директорий
            if os.path.isfile(path):
                subprocess.Popen(["explorer", "/select,", path])
            else:
                subprocess.Popen(["explorer", path])
        elif sys.platform == "darwin":
            # macOS: open -R выделяет файл в Finder
            subprocess.Popen(["open", "-R", path])
        else:
            # Linux/Unix: xdg-open открывает папку
            target = os.path.dirname(path) if os.path.isfile(path) else path
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception:
        return False


# ──────────────────────────────────────────────────────────────────────
# Базовый класс меню
# ──────────────────────────────────────────────────────────────────────

class BaseContextMenu(QMenu):
    """Базовое меню с единой стилизацией."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        _apply_menu_style(self)


# ──────────────────────────────────────────────────────────────────────
# Фабрика меню (сборка действий)
# ──────────────────────────────────────────────────────────────────────

class ContextMenuFactory:
    """Строитель контекстных меню: набор статических методов для типовых меню."""

    # ──────────────────────────────────────────
    # Вспомогательные методы
    # ──────────────────────────────────────────

    @staticmethod
    def _add_action(menu: QMenu, text: str, callback: Callable, icon: QIcon | None = None) -> QAction:
        act = menu.addAction(text)
        if icon:
            act.setIcon(icon)
        act.triggered.connect(callback)
        return act

    @staticmethod
    def _add_separator(menu: QMenu) -> None:
        menu.addSeparator()

    # ──────────────────────────────────────────
    # Стандартные действия (реиспользуемые)
    # ──────────────────────────────────────────

    @staticmethod
    def add_open_in_explorer(menu: QMenu, path: str, is_file: bool = False) -> QAction:
        """Открыть файл/папку в системном проводнике."""
        return ContextMenuFactory._add_action(
            menu,
            t("show_in_explorer", "Показать в проводнике"),
            lambda: _open_in_explorer(path),
            icon=_fluent_icon("LINK"),
        )

    @staticmethod
    def add_open(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Открыть файл для просмотра/редактирования."""
        return ContextMenuFactory._add_action(
            menu, t("open", "Открыть"), callback, icon=_fluent_icon("VIEW")
        )

    @staticmethod
    def add_open_folder(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Открыть папку с выбранным файлом."""
        return ContextMenuFactory._add_action(
            menu, t("open_folder", "Открыть папку"), callback, icon=_fluent_icon("FOLDER")
        )

    @staticmethod
    def add_delete(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Удалить в корзину."""
        return ContextMenuFactory._add_action(
            menu, t("move_to_trash", "В Корзину"), callback, icon=_fluent_icon("DELETE")
        )

    @staticmethod
    def add_move_to(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Переместить в другую папку."""
        return ContextMenuFactory._add_action(
            menu, t("move_to", "Переместить в…"), callback, icon=_fluent_icon("MOVE")
        )

    @staticmethod
    def add_tags(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Управление тегами."""
        return ContextMenuFactory._add_action(
            menu, t("tags", "Теги…"), callback, icon=_fluent_icon("TAG")
        )

    @staticmethod
    def add_rating(menu: QMenu, callback: Callable[[int], None]) -> QMenu:
        """Оценка от 1 до 10 звёзд (0 снимает оценку)."""
        sub = menu.addMenu(t("rating", "Оценка"))
        _apply_menu_style(sub)
        sub.menuAction().setIcon(_fluent_icon("HEART"))
        sub.addAction(t('ui_9282942649f8', "Без оценки"), lambda: callback(0))
        for stars in range(1, 11):
            sub.addAction(f"{stars} ★", lambda s=stars: callback(s))
        return sub

    @staticmethod
    def add_compare(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Сравнить с эталоном."""
        return ContextMenuFactory._add_action(
            menu, t('ui_50f98a1dbacf', "Сравнить с эталоном…"), callback,
            icon=_fluent_icon("SEARCH_MIRROR"),
        )

    @staticmethod
    def add_scan(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Сканирование папки (полное, единая кнопка)."""
        return ContextMenuFactory._add_action(
            menu, t("rescan_folder", "Обновить базу папки"), callback, icon=_fluent_icon("SYNC")
        )

    @staticmethod
    def add_properties(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Открыть свойства выбранного файла."""
        return ContextMenuFactory._add_action(
            menu, t("properties", "Свойства"), callback, icon=_fluent_icon("INFO")
        )

    @staticmethod
    def add_rename(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Переименовать файл или папку."""
        return ContextMenuFactory._add_action(
            menu, t('ui_715e8f0c321e', "Переименовать"), callback, icon=_fluent_icon("EDIT")
        )

    @staticmethod
    def add_delete_folder(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Удалить папку в корзину."""
        return ContextMenuFactory._add_action(
            menu, t('ui_86ea33aef5e9', "Удалить"), callback, icon=_fluent_icon("REMOVE")
        )

    @staticmethod
    def add_remove_root(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Удалить папку из отслеживаемых."""
        return ContextMenuFactory._add_action(
            menu, t("remove_from_tracking", "Удалить из отслеживаемых"), callback,
            icon=_fluent_icon("REMOVE_FROM"),
        )

    @staticmethod
    def add_show_in_library(menu: QMenu, callback: Callable[[], None]) -> QAction:
        """Показать в библиотеке."""
        return ContextMenuFactory._add_action(
            menu, t("show_in_library", "Показать в библиотеке"), callback,
            icon=_fluent_icon("LIBRARY"),
        )

    # ──────────────────────────────────────────
    # Готовые меню для разных контекстов
    # ──────────────────────────────────────────

    @classmethod
    def create_folder_tree_menu(
        cls,
        parent: QWidget,
        path: str,
        on_scan: Callable,
        on_remove: Callable,
        on_rename: Callable,
        on_delete: Callable,
        on_tags: Callable | None = None,
        on_rating: Callable[[int], None] | None = None,
    ) -> BaseContextMenu:
        """Меню для дерева папок (левая панель главного окна)."""
        menu = BaseContextMenu(parent)

        # 1. Открыть в проводнике
        cls.add_open_in_explorer(menu, path)
        cls._add_separator(menu)

        # 2. Сканирование (одна кнопка) и переименование
        cls.add_scan(menu, on_scan)
        cls.add_rename(menu, on_rename)
        if on_tags is not None or on_rating is not None:
            # Массовые операции применяются ко всем фото выбранных папок
            # (включая вложенные) — удобно для одной или нескольких папок.
            if on_tags is not None:
                cls.add_tags(menu, on_tags)
            if on_rating is not None:
                cls.add_rating(menu, on_rating)
            cls._add_separator(menu)

        # 3. Удалить папку в корзину / из отслеживаемых
        cls.add_delete_folder(menu, on_delete)
        cls.add_remove_root(menu, on_remove)

        return menu

    @classmethod
    def create_photo_grid_menu(
        cls,
        parent: QWidget,
        on_open_folder: Callable,
        on_tags: Callable,
        on_delete: Callable,
        on_rename: Callable,
        file_path: str | None = None,
        on_move: Callable | None = None,
        on_rating: Callable[[int], None] | None = None,
        on_properties: Callable | None = None,
    ) -> BaseContextMenu:
        """Меню для сетки фото (главная библиотека), единый набор действий."""
        menu = BaseContextMenu(parent)
        cls.add_open_folder(menu, on_open_folder)
        if file_path:
            cls.add_open_in_explorer(menu, file_path)
        cls.add_tags(menu, on_tags)
        if on_rating is not None:
            cls.add_rating(menu, on_rating)
        cls.add_rename(menu, on_rename)
        if on_move is not None:
            cls.add_move_to(menu, on_move)
        if on_properties is not None:
            cls.add_properties(menu, on_properties)
        cls._add_separator(menu)
        cls.add_delete(menu, on_delete)
        return menu

    @classmethod
    def create_duplicates_group_menu(
        cls,
        parent: QWidget,
        folder_path: str,
        on_open_in_explorer: Callable,
        on_show_in_library: Callable,
    ) -> BaseContextMenu:
        """Меню для дерева групп дубликатов (левая панель DuplicatesPage)."""
        menu = BaseContextMenu(parent)

        cls.add_open_in_explorer(menu, folder_path)
        cls._add_separator(menu)
        cls.add_show_in_library(menu, on_show_in_library)

        return menu

    @classmethod
    def create_duplicates_grid_menu(
        cls,
        parent: QWidget,
        file_path: str,
        on_open: Callable,
        on_show_in_explorer: Callable,
        on_compare: Callable,
        on_tags: Callable,
        on_move: Callable,
        on_delete: Callable,
        on_rating: Callable[[int], None] | None = None,
    ) -> BaseContextMenu:
        """Меню для сетки карточек внутри группы дубликатов."""
        menu = BaseContextMenu(parent)

        cls.add_open(menu, on_open)
        cls.add_open_in_explorer(menu, file_path)
        cls.add_compare(menu, on_compare)
        cls.add_tags(menu, on_tags)
        if on_rating is not None:
            cls.add_rating(menu, on_rating)
        cls._add_separator(menu)
        cls.add_move_to(menu, on_move)
        cls.add_delete(menu, on_delete)

        return menu


# ──────────────────────────────────────────────────────────────────────
# Хелпер для автовыделения при ПКМ
# ──────────────────────────────────────────────────────────────────────

def ensure_selection_on_right_click(
    view: QWidget,
    pos: QPoint,
    get_index_at_pos: Callable[[QPoint], QPoint],
    selection_model,
) -> bool:
    """
    Гарантирует, что элемент под курсором ПКМ становится выбранным.
    
    Args:
        view: Виджет вида (QTreeView, QListView, QTableView, PhotoGridView)
        pos: Локальная позиция клика
        get_index_at_pos: Функция indexAt(pos) для данного вида
        selection_model: selectionModel() вида
    
    Returns:
        True, если элемент был валидным и выделен (или уже был выделен)
    """
    index = get_index_at_pos(pos)
    if not index.isValid():
        return False
    
    if selection_model is not None and not selection_model.isSelected(index):
        selection_model.select(
            index,
            selection_model.SelectionFlag.Select | selection_model.SelectionFlag.Rows
        )
        view.setCurrentIndex(index)
    return True