"""Рабочие клавиши без настроек шорткатов (удалённых в F.16).

Каждая клавиша проверяет текущую страницу MainWindow и перенаправляет
действие в библиотеку, просмотрщик или поиск дубликатов.
"""

from __future__ import annotations

import os

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLineEdit,
    QTextEdit,
)

from app.mixins_base import MixinBase
from app.models import ROW_PHOTO, PhotoListModel

# Цифры 1–9/0 — оценка выделенного фото. Нумпад порождает те же коды
# Key_0..Key_9 (Qt не различает их на уровне нативных keycode), поэтому
# отдельных Qt::Key_KP_* здесь нет — нумпад работает автоматически.
_DIGIT_KEYS: tuple[tuple[Qt.Key, int], ...] = tuple(
    (getattr(Qt.Key, f"Key_{d}"), d) for d in range(10)
)


class KeyShortcutsMixin(MixinBase):
    def _install_key_shortcuts(self):
        """Рабочие клавиши без настроек шорткатов (удалённых в F.16).

        Каждая клавиша проверяет текущую страницу и перенаправляет действие
        в библиотеку, просмотрщик или поиск дубликатов.
        """
        bindings = (
            (Qt.Key_Delete, self._key_delete),
            (Qt.Key_Return, self._key_enter),
            (Qt.Key_Enter, self._key_enter),
            (Qt.Key_Left, self._key_left),
            (Qt.Key_Right, self._key_right),
            (Qt.Key_Space, self._key_space),
            (Qt.Key_F2, self._key_rename),
        ) + tuple(
            # lambda с d=d: иначе все 20 шорткатов разделят последнюю цифру
            (key, (lambda d=d: self._key_rate(d)))
            for key, d in _DIGIT_KEYS
        )
        self._key_shortcuts: list[QShortcut] = []
        for key, slot in bindings:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(slot)
            self._key_shortcuts.append(shortcut)

    @staticmethod
    def _key_in_editor() -> bool:
        widget = QApplication.focusWidget()
        return isinstance(
            widget, (QLineEdit, QAbstractSpinBox, QComboBox, QTextEdit)
        )
    def _dup_is_active(self) -> bool:
        return self._dup_page is not None and self.pages.currentWidget() is self._dup_page
    def _key_delete(self):
        if self._key_in_editor():
            return
        if self._dup_is_active():
            page = self._dup_page
            if (
                page._stack.currentIndex() == 1
                and getattr(page._viewer, "_mode", "normal") == "compare"
            ):
                page._viewer._delete_current()
            else:
                page._delete_checked()
        elif self.pages.currentWidget() is self.photo_page:
            photo = self.photo_page._current_photo()
            if photo:
                self._delete_paths([photo["path"]])
        else:
            self._delete_selected()
    def _key_enter(self):
        if self._key_in_editor():
            return
        if self._dup_is_active():
            page = self._dup_page
            if page._stack.currentIndex() == 1:
                page._close_viewer()
            else:
                page._on_grid_open()
        elif self.pages.currentWidget() is self.photo_page:
            return
        else:
            index = self.grid.currentIndex()
            if index.isValid():
                self._open_photo(index.row())
    def _key_left(self):
        self._key_navigate(-1)
    def _key_right(self):
        self._key_navigate(1)
    def _key_navigate(self, delta: int):
        if self._key_in_editor():
            return
        if self._dup_is_active():
            page = self._dup_page
            if page._stack.currentIndex() == 1:
                # В режиме сравнения стрелки листают пары дубликатов,
                # в обычном — фото внутри текущей группы.
                if getattr(page._viewer, "_mode", "normal") == "compare":
                    page._open_adjacent_group(delta)
                else:
                    page._viewer._step(delta)
            else:
                tree = page._active_groups_tree()
                # QTreeWidget — не QListWidget: currentRow() у него нет.
                item = tree.currentItem()
                current = tree.indexFromItem(item).row() if item is not None else -1
                if current < 0:
                    row = 0 if delta > 0 else tree.topLevelItemCount() - 1
                else:
                    row = current + delta
                if 0 <= row < tree.topLevelItemCount():
                    tree.setCurrentItem(tree.topLevelItem(row))
        elif self.pages.currentWidget() is self.photo_page:
            self.photo_page.navigate(delta)
        else:
            index = self.grid.currentIndex()
            row = (index.row() if index.isValid() else 0) + delta
            new_index = self.model.index(row, 0)
            if new_index.isValid():
                self.grid.setCurrentIndex(
                    new_index, QItemSelectionModel.SelectionFlag.NoUpdate
                )
                self.grid.scrollTo(new_index)

    def _key_rename(self):
        """F2: переименовать папку в дереве или фото в активной ленте."""
        if self._key_in_editor():
            return
        tree = getattr(self, "tree", None)
        if tree is not None and tree.hasFocus():
            item = tree.currentItem()
            path = item.data(0, int(Qt.ItemDataRole.UserRole)) if item else None
            if (
                path
                and getattr(tree, "mode", "tree") != "tags"
                and os.path.isdir(path)
            ):
                self._rename_folder(path)
                return
        if self._dup_is_active():
            page = self._dup_page
            if page._stack.currentIndex() == 1:
                return
            index = page._grid.currentIndex()
            if index.isValid():
                path = page._grid_model.data(index, PhotoListModel.PathRole)
                if path:
                    self._rename_photo(path)
                    page._rebuild_feed()
            return
        if self.pages.currentWidget() is self.photo_page:
            photo = self.photo_page._current_photo()
            if photo:
                self._rename_photo(photo["path"])
            return
        if self.grid is None or self.model is None:
            return
        index = self.grid.currentIndex()
        if index.isValid() and self.model.data(index, PhotoListModel.RowKindRole) == ROW_PHOTO:
            path = self.model.data(index, PhotoListModel.PathRole)
            if path:
                self._rename_photo(path)

    def _key_rate(self, stars: int):
        """Цифры 0–9: оценка активного фото (0 снимает оценку).

        В просмотрщике — звёзды под текущим фото, в библиотеке — оценка
        выделенных карточек (как меню «Оценка»). В поиске дубликатов клавиши
        не перехватываются, чтобы не ломать чекбоксы.
        """
        if self._key_in_editor():
            return
        if not isinstance(stars, int) or not (0 <= stars <= 10):
            return
        if self._dup_is_active():
            return
        if self.pages.currentWidget() is self.photo_page:
            self.photo_page._on_star_clicked(stars)
        else:
            self._rate_selected(stars)

    def _key_space(self):
        if self._key_in_editor() or self.pages.currentWidget() is not self.photo_page:
            return
        if not self.photo_page.video_controls.isVisible():
            return
        player = self.photo_page.player
        if player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            player.pause()
        else:
            player.play()
