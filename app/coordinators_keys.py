"""Рабочие клавиши без настроек шорткатов (удалённых в F.16).

Каждая клавиша проверяет текущую страницу MainWindow и перенаправляет
действие в библиотеку, просмотрщик или поиск дубликатов.
"""

from __future__ import annotations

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
            self._dup_page._delete_checked()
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
