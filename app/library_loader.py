"""Фоновая загрузка данных библиотеки (T3.1).

Все тяжёлые чтения БД выполняются в QThread; результат приходит в UI-поток
через сигналы. UI-поток только рисует.
"""

from __future__ import annotations

import logging
import threading
import time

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
        # держим ссылки на все живые потоки: иначе Python соберёт QThread,
        # пока он ещё работает, и процесс упадёт
        self._threads: list[_LoadThread] = []
        # после stop() (закрытие окна) новые задачи больше не запускаются:
        # иначе отложенные сигналы стартуют поток уже после wait(), и Qt
        # уничтожит работающий QThread — процесс упадёт с SIGABRT
        self._closed = False

    def _start(self, kind, fn, *args, **kwargs) -> _LoadThread | None:
        if self._closed:
            return None
        # мягко отменяем предыдущую задачу; wait() в UI-потоке не делаем —
        # старый поток сам завершится и его результат отсеют проверки
        if self._thread is not None and self._thread.isRunning():
            self._thread.stop()
        self._threads = [t for t in self._threads if t.isRunning()]
        self._thread = _LoadThread(kind, fn, *args, **kwargs)
        self._threads.append(self._thread)
        return self._thread

    def stop(self):
        """Попросить все активные загрузки завершиться и запретить новые."""
        self._closed = True
        for thread in list(self._threads):
            thread.stop()
        self._threads = [t for t in self._threads if t.isRunning()]

    def wait(self, ms: int = 3000) -> bool:
        """Дождаться активных загрузок. Возвращает False, если кто-то не вышел.

        Таймаут должен быть больше PRAGMA busy_timeout (5 с): поток может
        всё ещё ждать SQLite-лок, и раньше времени destroyed QThread ронял
        процесс на выходе.
        """
        deadline = time.monotonic() + ms / 1000
        while True:
            running = [t for t in self._threads if t.isRunning()]
            if not running:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                for thread in running:
                    logger.error("загрузка %s не завершилась за %d мс", thread._kind, ms)
                return False
            for thread in running:
                thread.wait(max(1, int(left * 1000)))

    def load_overview(self, sort, desc, min_rating: int = 0):
        def fn(_stop=None):
            photos = self.catalog.get_all_photos(sort, desc, limit=5000, min_rating=min_rating)
            from app import feed as feed_mod
            photos, sections = feed_mod.group_photos(photos, self.catalog)
            return (photos, sections)
        return self._start("overview", fn)

    def load_folder(self, path, sort, desc, page_size: int = 2000, min_rating: int = 0):
        """Первая страница поддерева + общее число + секции (всё в потоке)."""
        def fn(_stop=None):
            total = self.catalog.count_photos_subtree(path, min_rating=min_rating)
            if _stop is not None and _stop.is_set():
                return None
            first = self.catalog.get_photos_subtree_page(
                path, sort, desc, 0, page_size, min_rating=min_rating
            )
            # folder_sections — тяжёлый SQL, проверяем отмену прямо перед ним
            if _stop is not None and _stop.is_set():
                return None
            sections = self.catalog.folder_sections(path, sort, desc, min_rating)
            return (first, total, sections)
        return self._start("folder", fn)

    def make_folder_pager(self, path, sort, desc, first_page, page_size: int = 2000, min_rating: int = 0):
        """Функция (offset, limit) для модели: страницы поддерева из БД.

        Первая страница уже загружена — отдаём её без запроса, чтобы
        setVirtualSource не ходил в SQL из UI-потока.
        """
        cached_first = list(first_page or [])
        lock = threading.Lock()

        def fetch(offset: int, limit: int):
            if offset == 0:
                return cached_first[:limit]
            with lock:
                return self.catalog.get_photos_subtree_page(
                    path, sort, desc, offset, limit, min_rating=min_rating
                )

        return fetch

    def load_rated(self, folder, sort, desc, min_rating: int = 0):
        def fn(_stop=None):
            # subtree: выбор корня в дереве показывает и оценённые фото из
            # вложенных папок (счётчик в дереве считает всё поддерево)
            return self.catalog.photos_with_ratings(
                folder, min_rating=min_rating, subtree=True,
                sort=sort, reverse=desc,
            )
        return self._start("rated", fn)

    def load_tagged(self, folder, sort, desc, min_rating: int = 0):
        def fn(_stop=None):
            # subtree: корень без собственных фото иначе давал пустую сетку
            # при ненулевом счётчике «папки с тегами»
            return self.catalog.photos_with_any_tag(
                sort, desc, min_rating=min_rating, folder=folder or None, subtree=True
            )
        return self._start("tagged", fn)

    def load_tag(self, tag, sort, desc, all_tags=False, min_rating: int = 0):
        def fn(_stop=None):
            if tag:
                return self.catalog.photos_with_tag(tag, sort, desc, min_rating=min_rating)
            if all_tags:
                return self.catalog.photos_with_any_tag(sort, desc, min_rating=min_rating)
            return []
        return self._start("tag", fn)

    def search(self, query, sort, desc, exts, min_rating: int = 0):
        def fn(_stop=None):
            return self.catalog.search_photos(
                query, sort, desc, limit=5000, exts=exts, min_rating=min_rating
            )
        return self._start("search", fn)
