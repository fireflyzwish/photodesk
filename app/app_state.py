"""Реактивное глобальное состояние приложения (T3.4)."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal


class AppState(QObject):
    currentFolderChanged = Signal(str)
    currentTagChanged = Signal(str)
    sortChanged = Signal(str, bool)          # key, desc
    folderSortChanged = Signal(str, bool)    # key, desc
    thumbSizeChanged = Signal(str)
    searchTextChanged = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current_folder: str = ""
        self._current_tag: str = ""
        self._sort_key: str = "name"
        self._sort_desc: bool = False
        self._folder_sort_key: str = "name"
        self._folder_sort_desc: bool = False
        self._thumb_size: str = "medium"
        self._search_text: str = ""

    @property
    def current_folder(self) -> str:
        return self._current_folder

    @current_folder.setter
    def current_folder(self, value: str):
        if value != self._current_folder:
            self._current_folder = value
            self.currentFolderChanged.emit(value)

    @property
    def current_tag(self) -> str:
        return self._current_tag

    @current_tag.setter
    def current_tag(self, value: str):
        if value != self._current_tag:
            self._current_tag = value
            self.currentTagChanged.emit(value)

    @property
    def sort_key(self) -> str:
        return self._sort_key

    @property
    def sort_desc(self) -> bool:
        return self._sort_desc

    def set_sort(self, key: str, desc: bool):
        if key != self._sort_key or desc != self._sort_desc:
            self._sort_key = key
            self._sort_desc = desc
            self.sortChanged.emit(key, desc)

    @property
    def folder_sort_key(self) -> str:
        return self._folder_sort_key

    @property
    def folder_sort_desc(self) -> bool:
        return self._folder_sort_desc

    def set_folder_sort(self, key: str, desc: bool):
        if key != self._folder_sort_key or desc != self._folder_sort_desc:
            self._folder_sort_key = key
            self._folder_sort_desc = desc
            self.folderSortChanged.emit(key, desc)

    @property
    def thumb_size(self) -> str:
        return self._thumb_size

    @thumb_size.setter
    def thumb_size(self, value: str):
        if value != self._thumb_size:
            self._thumb_size = value
            self.thumbSizeChanged.emit(value)

    @property
    def search_text(self) -> str:
        return self._search_text

    @search_text.setter
    def search_text(self, value: str):
        if value != self._search_text:
            self._search_text = value
            self.searchTextChanged.emit(value)