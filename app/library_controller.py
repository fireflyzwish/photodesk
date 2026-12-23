"""Контроллер библиотеки (T3.2): состояние папки/тега/обзора."""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, Signal

from app.i18n import t
from app.library_loader import LibraryLoader


class LibraryController(QObject):
    overviewReady = Signal(object, object)               # photos, sections
    folderReady = Signal(str, object, int, object, object)  # path, first page, total, sections, pager
    tagReady = Signal(str, object)                       # title, photos
    ratedReady = Signal(str, object)                     # title, photos
    taggedReady = Signal(str, object)                    # title, photos
    titleChanged = Signal(str)

    def __init__(self, catalog, model, parent=None, page_size: int = 2000):
        super().__init__(parent)
        self.catalog = catalog
        self.model = model
        self.loader = LibraryLoader(catalog, self)
        self.page_size = page_size
        self.current_folder: str | None = None
        self.current_tag: str = ""
        self.all_tags_view: bool = False
        self.search_text: str = ""
        self._sort: str = "name"
        self._sort_desc: bool = False
        self._token: int = 0

    # ------------------------------------------------------------ обзор
    def load_overview(self, sort, desc, min_rating: int = 0):
        self._token += 1
        token = self._token
        self.current_folder = None
        self.current_tag = ""
        self.all_tags_view = False
        self.search_text = ""
        self.titleChanged.emit(t("all_photos", "Все фото"))
        thread = self.loader.load_overview(sort, desc, min_rating)
        if thread is None:  # загрузчик закрыт (выход из приложения)
            return None
        thread.result.connect(lambda k, p, e, token=token: self._on_overview_loaded(k, p, e, token))
        thread.start()
        return thread

    def _on_overview_loaded(self, kind, payload, extra, token):
        if token != self._token or kind != "overview" or payload is None:
            return
        photos, sections = payload
        self.overviewReady.emit(photos, sections)

    # ------------------------------------------------------------ оценки
    def load_rated(self, folder, sort, desc, min_rating: int = 0):
        self._token += 1
        token = self._token
        title = t("rated_photos", "Оценённые фото")
        self.titleChanged.emit(title)
        thread = self.loader.load_rated(folder, sort, desc, min_rating)
        if thread is None:
            return None
        thread.result.connect(
            lambda k, p, e, title=title, token=token: self._on_rated_loaded(k, p, e, title, token)
        )
        thread.start()
        return thread

    def _on_rated_loaded(self, kind, payload, extra, title, token):
        if token != self._token or kind != "rated" or payload is None:
            return
        self.ratedReady.emit(title, payload)

    # ------------------------------------------------------------ помеченные фото
    def load_tagged(self, folder, sort, desc, min_rating: int = 0):
        self._token += 1
        token = self._token
        title = t("tagged_folders", "Папки с тегами")
        self.titleChanged.emit(title)
        thread = self.loader.load_tagged(folder, sort, desc, min_rating)
        if thread is None:
            return None
        thread.result.connect(
            lambda k, p, e, title=title, token=token: self._on_tagged_loaded(k, p, e, title, token)
        )
        thread.start()
        return thread

    def _on_tagged_loaded(self, kind, payload, extra, title, token):
        if token != self._token or kind != "tagged" or payload is None:
            return
        self.taggedReady.emit(title, payload)

    # ------------------------------------------------------------ папка
    def on_folder_selected(self, path, sort, desc, min_rating: int = 0):
        self._token += 1
        token = self._token
        self.current_folder = path
        self.current_tag = ""
        self.all_tags_view = False
        self.search_text = ""
        self._sort, self._sort_desc = sort, desc
        self.titleChanged.emit(os.path.basename(os.path.normpath(path)) or path)
        thread = self.loader.load_folder(path, sort, desc, self.page_size, min_rating)
        if thread is None:  # загрузчик закрыт (выход из приложения)
            return None
        thread.result.connect(
            lambda k, p, e, path=path, token=token, sort=sort, desc=desc, min_rating=min_rating:
            self._on_folder_loaded(k, p, e, path, token, sort, desc, min_rating)
        )
        thread.start()
        return thread

    def _on_folder_loaded(self, kind, payload, extra, path, token, sort, desc, min_rating: int = 0):
        if token != self._token or kind != "folder" or payload is None:
            return
        first, total, sections = payload
        pager = self.loader.make_folder_pager(
            path, sort, desc, first, self.page_size, min_rating
        )
        self.folderReady.emit(path, first, int(total or 0), sections or {}, pager)

    def reload_current_folder(self, sort, desc, min_rating: int = 0):
        path = self.current_folder
        if not path:
            return None
        return self.on_folder_selected(path, sort, desc, min_rating)

    # ------------------------------------------------------------ теги
    def on_tag_selected(self, tag, sort, desc, all_tags, min_rating: int = 0):
        self._token += 1
        token = self._token
        self.current_tag = tag
        self.current_folder = None
        self.search_text = ""
        self.all_tags_view = all_tags
        self._sort, self._sort_desc = sort, desc
        title = t("tag_title_fmt", "Тег: {tag}").format(tag=tag) if tag else t("all_tags", "Все теги")
        self.titleChanged.emit(title)
        thread = self.loader.load_tag(tag, sort, desc, all_tags, min_rating)
        if thread is None:  # загрузчик закрыт (выход из приложения)
            return None
        thread.result.connect(
            lambda k, p, e, title=title, token=token: self._on_tag_loaded(k, p, e, title, token)
        )
        thread.start()
        return thread

    def _on_tag_loaded(self, kind, payload, extra, title, token):
        if token != self._token or kind != "tag" or payload is None:
            return
        self.tagReady.emit(title, payload)

    def stop(self):
        self.loader.stop()
