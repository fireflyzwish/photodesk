"""Фоновая загрузка данных библиотеки (T3.1).

Все тяжёлые чтения БД выполняются в QThread; результат приходит в UI-поток
через сигналы. UI-поток только рисует.
"""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, QThread, Signal

logger = logging.getLogger(__name__)


class _LoadThread(QThread):
    result = Signal(str, object, object)  # kind, payload, extra

    def __init__(self, kind: str, fn, *args, **kwargs):
        super().__init__()
        self._kind = kind
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            out = self._fn(*self._args, **self._kwargs, _stop=self._stop)
            if self._stop.is_set():
                return
            self.result.emit(self._kind, out, None)
        except Exception as exc:
            logger.warning("library load failed: %s", exc, exc_info=True)
            self.result.emit(self._kind, None, str(exc))


class LibraryLoader(QObject):
    """Обёртка над фоновыми загрузками."""

    def __init__(self, catalog, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self._thread: _LoadThread | None = None

    def _start(self, kind, fn, *args, **kwargs):
        # отменить предыдущую задачу
        if self._thread is not None and self._thread.isRunning():
            self._thread.stop()
            self._thread.wait(3000)
        self._thread = _LoadThread(kind, fn, *args, **kwargs)
        return self._thread

    def load_overview(self, sort, desc):
        def fn(_stop=None):
            photos = self.catalog.get_all_photos(sort, desc, limit=5000)
            from app import feed as feed_mod
            photos, sections = feed_mod.group_photos(photos, self.catalog)
            return (photos, sections)
        return self._start("overview", fn)

    def load_folder(self, path, sort, desc):
        def fn(_stop=None):
            photos = self.catalog.get_photos_subtree(path, sort, desc)
            return photos
        return self._start("folder", fn)

    def load_tag(self, tag, sort, desc, all_tags=False):
        def fn(_stop=None):
            if tag:
                return self.catalog.photos_with_tag(tag, sort, desc)
            if all_tags:
                return self.catalog.photos_with_any_tag(sort, desc)
            return []
        return self._start("tag", fn)

    def search(self, query, sort, desc, exts):
        def fn(_stop=None):
            return self.catalog.search_photos(query, sort, desc, limit=5000, exts=exts)
        return self._start("search", fn)