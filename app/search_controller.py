"""Контроллер поиска (T3.2): дебаунс, кэш, группировка."""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, QTimer, Signal

from app.library_loader import LibraryLoader

# сколько разных запросов держим в кэше (каждый — до 5000 записей)
SEARCH_CACHE_LIMIT = 8
# пауза после ввода: даём пользователю допечатать запрос и не делаем поиск
# на каждом символе. Очистка поля применяется сразу, без этой паузы.
SEARCH_DEBOUNCE_MS = 2000


class SearchController(QObject):
    searchReady = Signal(str, object, object)  # text, photos, sections
    titleChanged = Signal(str)

    def __init__(self, catalog, model, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.model = model
        self.loader = LibraryLoader(catalog, self)
        self.cache: dict[tuple, list] = {}
        self.search_folders: set = set()
        self.search_match_counts: dict = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._timer.timeout.connect(self._flush)
        self._pending_text: str = ""
        self._sort: str = "name"
        self._desc: bool = False
        self._min_rating: int = 0
        self._token: int = 0

    def schedule(self, text: str, sort: str = "name", desc: bool = False, min_rating: int = 0):
        pending = text.strip()
        # Повторный вызов с тем же запросом не должен отодвигать таймер:
        # иначе ручной вызов и сработавший UI-таймер запускают поиск только
        # через две паузы подряд.
        if (
            self._timer.isActive()
            and pending == self._pending_text.strip()
            and sort == self._sort
            and desc == self._desc
            and min_rating == self._min_rating
        ):
            return
        # любое изменение запроса/сортировки делает прежние ответы устаревшими
        self._token += 1
        self._pending_text = text
        self._sort, self._desc, self._min_rating = sort, desc, min_rating
        if not pending:
            self.cancel()
        else:
            self._timer.start()

    def run_now(self, text: str, sort: str = "name", desc: bool = False, min_rating: int = 0):
        """Немедленный поиск без дебаунса (смена сортировки/фильтра в поиске)."""
        self._token += 1
        self._pending_text = text
        self._sort, self._desc, self._min_rating = sort, desc, min_rating
        self._timer.stop()
        self._flush()

    def cancel(self):
        """Сбросить отложенный поиск (поле очищено / ушли из поиска)."""
        self._timer.stop()
        self._pending_text = ""
        self._token += 1

    def invalidate_cache(self):
        """Сбросить кэш результатов: каталог изменился (файлы/теги/оценки)."""
        self.cache.clear()

    def _flush(self):
        text = self._pending_text.strip()
        if not text:
            return
        token = self._token
        key = (text, self._sort, self._desc, self._min_rating)
        if key in self.cache:
            self._emit_results(text, self.cache[key])
            return
        self.titleChanged.emit(f"Поиск: {text}")
        thread = self.loader.search(text, self._sort, self._desc, None, self._min_rating)
        if thread is None:  # загрузчик закрыт (выход из приложения)
            return
        thread.result.connect(
            lambda k, p, e, text=text, key=key, token=token: self._on_loaded(k, p, e, text, key, token)
        )
        thread.start()

    def _on_loaded(self, kind, payload, extra, text, key, token):
        if token != self._token or kind != "search" or payload is None:
            return
        results = payload
        if len(self.cache) >= SEARCH_CACHE_LIMIT:
            self.cache.pop(next(iter(self.cache)), None)
        self.cache[key] = results
        self._emit_results(text, results)

    def _emit_results(self, text, results):
        self.search_folders = set()
        self.search_match_counts.clear()
        for r in results:
            folder = os.path.dirname(r["path"])
            self.search_folders.add(folder)
            self.search_match_counts[folder] = self.search_match_counts.get(folder, 0) + 1
        from app import feed as feed_mod
        photos, sections = feed_mod.group_photos(results, self.catalog)
        self.searchReady.emit(text, photos, sections)

    def stop(self):
        self._timer.stop()
        self.loader.stop()
