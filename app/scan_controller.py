"""Контроллер фонового сканирования папок.

Вынесенная из ``MainWindow`` оркестрация автообновления базы: расписание,
применение настроек, обход корней в режиме «сканировать всегда». Само чтение
папок и запись в БД по-прежнему выполняются в ``Worker`` (QThread) —
контроллер только решает, когда и какие корни сканировать, и делегирует
фактическую работу через ``scan_root``.
"""

import time

from PySide6.QtCore import QObject, QTimer

from app import scan_settings


class ScanController(QObject):
    def __init__(self, settings, catalog, scan_root, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.catalog = catalog
        self._scan_root = scan_root  # callable(folder, select=False, full=...)
        self._auto_timer = QTimer(self)
        self._auto_timer.timeout.connect(self.auto_scan)

    def apply_settings(self):
        """Применить интервал периодического сканирования из настроек."""
        cfg = scan_settings.load(self.settings)
        self._auto_timer.stop()
        if cfg["scan/periodic"]:
            self._auto_timer.setInterval(cfg["scan/interval_min"] * 60 * 1000)
            self._auto_timer.start()

    def auto_scan(self):
        """Фоновое обновление по таймеру/при запуске."""
        self.scan_all(None)

    def scan_all(self, full=None):
        """Обновить все корни в режиме «сканировать всегда».

        full=None — по расписанию: быстро, а полное — когда с прошлого
        полного прошло больше «Полное сканирование раз в N часов».
        """
        cfg = scan_settings.load(self.settings)
        every = cfg["scan/full_every_h"] * 3600
        last = scan_settings.last_full_times(self.settings)
        now = time.time()
        for root in self.catalog.list_roots():
            if root["mode"] != "always":
                continue
            if full is None:
                due = every > 0 and now - last.get(root["path"], 0.0) >= every
            else:
                due = full
            started = self._scan_root(root["path"], select=False, full=due)
            # started is False — скан не запущен (уже идёт другой/закрытие):
            # нельзя отмечать полный скан выполненным, иначе он будет пропущен
            # до следующего интервала. None — совместимость со старыми колбэками.
            if due and started is not False:
                # Отметить запуск полного скана: без этой записи last_full_times()
                # всегда пуст и полный скан стартовал при каждом автозапуске.
                # Отметка ставится на момент запуска — скан может идти минуты,
                # но это всё равно лучше, чем полный обход каждые interval_min.
                scan_settings.mark_full_done(self.settings, root["path"])
                self.settings.sync()

    def schedule_startup(self, delay_ms):
        """Отложить первый фоновый скан на delay_ms после открытия окна."""
        QTimer.singleShot(delay_ms, self.auto_scan)

    def stop(self):
        self._auto_timer.stop()