"""Единый кэш миниатюр (T1.2).

Только UI-поток. Без блокировок. LRU по (path, size, dpr).
"""

from __future__ import annotations

import logging
import os
import sys
from collections import OrderedDict

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPixmap

logger = logging.getLogger(__name__)

MIN_BUDGET_MB = 64
MAX_BUDGET_MB = 1024
DEFAULT_BUDGET_MB = 150


class ThumbnailManager:
    def __init__(self, budget_mb: int = DEFAULT_BUDGET_MB):
        self.budget_bytes = self._clamp_budget(budget_mb) * 1024 * 1024
        # key -> (QPixmap, size_bytes, version)
        self._cache: OrderedDict[tuple, tuple[QPixmap, int, int]] = OrderedDict()
        self._current_bytes: int = 0
        self._version: dict[str, int] = {}
        # счётчики
        self.hits: int = 0
        self.misses: int = 0
        self.evictions: int = 0
        # чтобы не чистить кэш каждые 30 с после одного пика RSS
        self._pressure_active = False

    @staticmethod
    def _clamp_budget(mb: int) -> int:
        try:
            mb = int(mb)
        except (TypeError, ValueError):
            mb = DEFAULT_BUDGET_MB
        return max(MIN_BUDGET_MB, min(MAX_BUDGET_MB, mb))

    def set_budget(self, mb: int):
        self.budget_bytes = self._clamp_budget(mb) * 1024 * 1024
        self._evict()

    def _key(self, path: str, size: int, dpr: float = 1.0) -> tuple:
        return (path, int(size), round(dpr, 2))

    def version_of(self, path: str) -> int:
        return self._version.get(path, 0)

    def bump_version(self, path: str):
        self._version[path] = self._version.get(path, 0) + 1
        # инвалидировать все ключи с этим путём
        for k in [k for k in self._cache if k[0] == path]:
            pm, sz, _ = self._cache.pop(k)
            self._current_bytes -= sz
            self.evictions += 1

    def get(self, path: str, size: int, dpr: float = 1.0) -> QPixmap | None:
        key = self._key(path, size, dpr)
        item = self._cache.get(key)
        if item is not None:
            pm, sz, ver = item
            if ver == self._version.get(path, 0):
                self._cache.move_to_end(key)
                self.hits += 1
                return pm
            # устарела версия — удаляем
            del self._cache[key]
            self._current_bytes -= sz
            self.evictions += 1
        self.misses += 1
        return None

    def put(self, path: str, size: int, pm: QPixmap, dpr: float = 1.0):
        if pm is None or pm.isNull():
            return
        key = self._key(path, size, dpr)
        sz = pm.width() * pm.height() * 4
        # если уже есть — убрать старый
        if key in self._cache:
            _, old_sz, _ = self._cache.pop(key)
            self._current_bytes -= old_sz
        self._cache[key] = (pm, sz, self._version.get(path, 0))
        self._current_bytes += sz
        self._cache.move_to_end(key)
        self._evict()

    def invalidate(self, path: str):
        self.bump_version(path)

    def _evict(self):
        # не вытеснять только что добавленные: evict пока бюджет превышен
        while self._current_bytes > self.budget_bytes and self._cache:
            key, (_, sz, _) = next(iter(self._cache.items()))
            del self._cache[key]
            self._current_bytes -= sz
            self.evictions += 1
            logger.debug("evict %s, bytes=%d", key[0], sz)

    def clear(self):
        self._cache.clear()
        self._current_bytes = 0
        # Версии хранятся по каждому пути, у которого когда-либо менялся
        # mtime. Без очистки этот словарь рос бы весь сеанс, даже когда
        # сами pixmap уже вытеснены ( утечка на большой библиотеке).
        self._version.clear()

    @staticmethod
    def process_rss_mb() -> float:
        """ТЕКУЩАЯ RSS процесса в МБ, без внешних зависимостей.

        resource.ru_maxrss — это *.пик* за всё время жизни процесса: он не
        уменьшается после освобождения памяти. Использование пика приводило
        к бесконечной очистке кэша каждые 30 с после первого же большого
        пика (hit rate ~0, постоянная перегенерация миниатюр).
        """
        if sys.platform == "linux":
            try:
                with open("/proc/self/statm", encoding="ascii") as f:
                    resident_pages = int(f.read().split()[1])
                return resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
            except (OSError, ValueError, IndexError):
                pass
        if sys.platform == "darwin":
            import resource  # нет /proc; лучшее из доступного без зависимостей
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if ctypes.windll.kernel32.GetProcessMemoryInfo(
                ctypes.windll.kernel32.GetCurrentProcess(),
                ctypes.byref(counters),
                counters.cb,
            ):
                return counters.WorkingSetSize / (1024 * 1024)
        return 0.0

    def check_memory_pressure(self, threshold_mb: float = 1500.0) -> bool:
        """При превышении порога RSS очищает кэш. Возвращает True, если сработало."""
        rss = self.process_rss_mb()
        # гистерезис: после очистки не трогать кэш, пока RSS не упадёт
        # заметно ниже порога — иначе каждые 30 с кэш очищается заново
        if rss < threshold_mb * 0.9:
            self._pressure_active = False
        if rss > threshold_mb and not self._pressure_active:
            self._pressure_active = True
            logger.warning(
                "Memory pressure: RSS %.1f MB > %.1f MB — clearing thumbnail cache",
                rss,
                threshold_mb,
            )
            self.clear()
            return True
        return False

    def get_scaled(self, path: str, size: QSize, pm: QPixmap) -> QPixmap:
        """Масштабированная под карточку миниатюра (входит в тот же бюджет)."""
        key = (path, size.width(), size.height(), "scaled")
        item = self._cache.get(key)
        if item is not None:
            spm, sz, ver = item
            if ver == self._version.get(path, 0):
                self._cache.move_to_end(key)
                self.hits += 1
                return spm
        scaled = pm.scaled(
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        # store under scaled key
        sz = scaled.width() * scaled.height() * 4
        if key in self._cache:
            _, old_sz, _ = self._cache.pop(key)
            self._current_bytes -= old_sz
        self._cache[key] = (scaled, sz, self._version.get(path, 0))
        self._current_bytes += sz
        self._cache.move_to_end(key)
        self._evict()
        self.misses += 1
        return scaled

    def stats(self) -> dict:
        return {
            "items": len(self._cache),
            "bytes": self._current_bytes,
            "budget": self.budget_bytes,
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
        }