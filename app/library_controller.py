"""Контроллер библиотеки (T3.2): состояние папки/тега/обзора."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from app.library_loader import LibraryLoader


class LibraryController(QObject):
    overviewReady = Signal(object, object)   # photos, sections
    folderReady = Signal(str, object, object)  # path, photos, sections
    tagReady = Signal(str, object)            # title, photos
    titleChanged = Signal(str)

    def __init__(self, catalog, model, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.model = model
        self.loader = LibraryLoader(catalog, self)
        self.current_folder: str | None = None
        self.current_tag: str = ""
        self.all_tags_view: bool = False
        self.search_text: str = ""

    def load_overview(self, sort, desc):
        self.current_folder = None
        self.current_tag = ""
        self.all_tags_view = False
        self.search_text = ""
        self.titleChanged.emit("Все фото")
        thread = self.loader.load_overview(sort, desc)
        thread.result.connect(self._on_overview_loaded)
        thread.start()
        return thread

    def _on_overview_loaded(self, kind, payload, extra):
        if kind != "overview" or payload is None:
            return
        photos, sections = payload
        self.overviewReady.emit(photos, sections)

    def on_folder_selected(self, path, sort, desc, build_sections):
        self.current_folder = path
        self.current_tag = ""
        self.all_tags_view = False
        self.search_text = ""
        self.titleChanged.emit(path.split("/")[-1] or path)
        thread = self.loader.load_folder(path, sort, desc)
        thread.result.connect(lambda k, p, e, path=path, build_sections=build_sections:
                             self._on_folder_loaded(k, p, e, path, build_sections))
        thread.start()
        return thread

    def _on_folder_loaded(self, kind, payload, extra, path, build_sections):
        if kind != "folder" or payload is None:
            return
        photos = payload
        sections = build_sections(path)
        self.folderReady.emit(path, photos, sections)

    def on_tag_selected(self, tag, sort, desc, all_tags):
        self.current_tag = tag
        self.current_folder = None
        self.search_text = ""
        self.all_tags_view = all_tags
        title = f"Тег: {tag}" if tag else "Все теги"
        self.titleChanged.emit(title)
        thread = self.loader.load_tag(tag, sort, desc, all_tags)
        thread.result.connect(lambda k, p, e, title=title: self._on_tag_loaded(k, p, e, title))
        thread.start()
        return thread

    def _on_tag_loaded(self, kind, payload, extra, title):
        if kind != "tag" or payload is None:
            return
        self.tagReady.emit(title, payload)

    def reload_current_folder(self, sort, desc, build_sections):
        path = self.current_folder
        if not path:
            return
        thread = self.loader.load_folder(path, sort, desc)
        thread.result.connect(lambda k, p, e, path=path, build_sections=build_sections:
                             self._on_reload_loaded(k, p, e, path, build_sections))
        thread.start()
        return thread

    def _on_reload_loaded(self, kind, payload, extra, path, build_sections):
        if kind != "folder" or payload is None:
            return
        photos = payload
        sections = build_sections(path)
        self.folderReady.emit(path, photos, sections)