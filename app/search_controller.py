"""Контроллер поиска (T3.2): дебаунс, кэш, группировка."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal, QTimer

from app.library_loader import LibraryLoader


class SearchController(QObject):
    searchReady = Signal(str, object, object)  # text, photos, sections
    titleChanged = Signal(str)

    def __init__(self, catalog, model, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.model = model
        self.loader = LibraryLoader(catalog, self)
        self.cache: dict[str, list] = {}
        self.search_folders: set = set()
        self.search_match_counts: dict = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._flush)
        self._pending_text: str = ""

    def schedule(self, text: str):
        self._pending_text = text
        if not text.strip():
            self._timer.stop()
            self._flush()
        else:
            self._timer.start()

    def _flush(self):
        text = self._pending_text.strip()
        if not text:
            return
        if text in self.cache:
            results = self.cache[text]
            self._emit_results(text, results)
            return
        self.titleChanged.emit(f"Поиск: {text}")
        thread = self.loader.search(text, "name", False, None)
        thread.result.connect(lambda k, p, e, text=text: self._on_loaded(k, p, e, text))
        thread.start()

    def _on_loaded(self, kind, payload, extra, text):
        if kind != "search" or payload is None:
            return
        results = payload
        self.cache[text] = results
        self._emit_results(text, results)

    def _emit_results(self, text, results):
        self.search_folders = set()
        self.search_match_counts.clear()
        for r in results:
            folder = __import__("os").path.dirname(r["path"])
            self.search_folders.add(folder)
            self.search_match_counts[folder] = self.search_match_counts.get(folder, 0) + 1
        from app import feed as feed_mod
        photos, sections = feed_mod.group_photos(results, self.catalog)
        self.searchReady.emit(text, photos, sections)