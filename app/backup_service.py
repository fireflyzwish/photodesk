"""Фоновый сервис бэкапа БД (T4.1)."""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, QTimer, Signal

logger = logging.getLogger(__name__)


class BackupService(QObject):
    backupDone = Signal(str)
    backupFailed = Signal(str)

    def __init__(self, catalog, parent=None, interval_ms: int = 24 * 3600 * 1000, keep: int = 10):
        super().__init__(parent)
        self._catalog = catalog
        self._keep = int(keep)
        self._timer = QTimer(self)
        self._timer.setInterval(max(1000, interval_ms))
        self._timer.timeout.connect(self.backup_now)
        # Отложенный первый запуск храним как члена: иначе stop() не может
        # его отменить и бэкап стартует уже после закрытия окна.
        self._first_timer = QTimer(self)
        self._first_timer.setSingleShot(True)
        self._first_timer.setInterval(5 * 60 * 1000)
        self._first_timer.timeout.connect(self.backup_now)
        self._running = False
        self._closing = False

    def start(self):
        if self._running:
            return
        self._running = True
        self._closing = False
        # первый бэкап через 5 минут после старта
        self._first_timer.start()
        self._timer.start()

    def pause(self):
        """Выключить автоматические бэкапы, не запрещая ручной запуск.

        В отличие от stop() (закрытие окна) не выставляет _closing: кнопка
        «Создать бэкап БД сейчас» должна работать и при выключенном авто-бэкапе.
        """
        self._running = False
        self._timer.stop()
        self._first_timer.stop()

    def stop(self):
        self._running = False
        self._closing = True
        self._timer.stop()
        self._first_timer.stop()
        # закрытие: не оставлять незавершённый бэкап висящим в фоне
        self.wait()

    def backup_now(self):
        # Ручной вызов разрешён и без start() (тесты, кнопка «Бэкап сейчас»),
        # но после stop() никакой таймер не должен запускать запись в БД.
        if self._closing:
            return
        # если предыдущий бэкап ещё идёт, новый тик/кнопка не должны
        # плодить потоки и перезаписывать тот же файл с секундным stamp'ом
        current = getattr(self, "_thread", None)
        if current is not None and current.is_alive():
            logger.info("бэкап уже выполняется — тик пропущен")
            return
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def _worker(self):
        try:
            path = self._catalog.backup(keep=self._keep)
            self.backupDone.emit(path)
        except Exception as exc:
            logger.warning("backup failed", exc_info=True)
            self.backupFailed.emit(str(exc))

    def wait(self, timeout: float = 10.0):
        t = getattr(self, "_thread", None)
        if t is not None and t.is_alive():
            t.join(timeout)