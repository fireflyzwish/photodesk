"""Фоновые операции через общую панель задач (очередь, отмена, статусы).

Вынесено из ``MainWindow``: ``_run_with_progress`` запускает тяжёлые
операции (скан, оптимизация, сброс кэша дубликатов, очистка пустых папок,
превью видео) в QThread и ведёт их через панель задач.

Историческая ошибка: локальная переменная ``t`` затеняла функцию перевода
``app.i18n.t``, поэтому на ветке ошибки диалог «Ошибка» не показывался
(``'_OpThread' object is not callable``). Поток переименован в ``th``.
"""

from __future__ import annotations

import logging
import threading
import time

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QMessageBox

from app.i18n import t
from app.mixins_base import MixinBase
from app.ui.task_queue import TaskPriority

logger = logging.getLogger(__name__)


class TaskRunnerMixin(MixinBase):
    def _run_with_progress(self, operation: str, param=None, title: str = ""):
        """Запустить операцию в фоне и показывать её в очереди задач.

        Раньше здесь был WindowModal QProgressDialog: поток был фоновым, но
        всё окно блокировалось, и нельзя было продолжить работу с библиотекой.
        Теперь прогресс, отмена и статус идут через общую панель задач.
        """
        if operation == "regen_video" and not self._confirm_regen_video_previews():
            return
        running = getattr(self, "_op_thread", None)
        if running is not None and running.isRunning():
            self.statusBar().showMessage(t("another_operation_running", "Другая операция уже выполняется"), 5000)
            return

        task_key = "scan" if operation == "scan" else f"op_{operation}"
        self._task_queue.add_task(
            task_key, title, "", cancellable=True, priority=TaskPriority.HIGH
        )

        class _OpThread(QThread):
            progress = Signal(int, int, str)
            finished_ok = Signal()
            finished_err = Signal(str)
            finished_cancelled = Signal()
            stage = Signal(str)  # "fts" — дальше операция не прерывается
            scanRootRequested = Signal(str, bool)  # старт скана — только в GUI-потоке

            def __init__(self, win, op, param):
                super().__init__()
                self.win = win
                self.op = op
                self.param = param
                self.done_total = 0
                self.result = None  # результат операций с возвратом данных
                self._cancel = threading.Event()

            def cancel(self):
                self._cancel.set()

            def is_cancelled(self) -> bool:
                return self._cancel.is_set()

            def run(self):
                try:
                    if self.op == "scan":
                        roots = [
                            r for r in self.win.catalog.list_roots()
                            if r.get("mode", "always") != "off"
                        ]
                        total_roots = len(roots)
                        for i, root in enumerate(roots):
                            if self.is_cancelled():
                                break
                            root_path = root["path"]
                            # скан запускает главный поток: _scan_root трогает
                            # виджеты и очередь задач, из этого потока нельзя
                            self.scanRootRequested.emit(root_path, self.param)
                            deadline = time.monotonic() + 10.0
                            while (
                                not self.win._is_scanning(root_path)
                                and not self.is_cancelled()
                                and time.monotonic() < deadline
                            ):
                                self.msleep(20)
                            if self.is_cancelled():
                                self._cancel_scan(root_path)
                                break
                            while (
                                self.win._is_scanning(root_path)
                                and not self.is_cancelled()
                            ):
                                self.msleep(100)
                            if self.is_cancelled():
                                self._cancel_scan(root_path)
                                break
                            self.progress.emit(i + 1, total_roots, t("ready_path_fmt", "Готово: {path}").format(path=root_path))
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                    elif self.op == "optimize":
                        if not self.win.catalog.optimize(
                            cancel=self.is_cancelled, on_stage=self.stage.emit
                        ):
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, t("optimization_done", "Оптимизация завершена"))
                    elif self.op == "reset_duplicates":
                        if not self.win.catalog.clear_duplicate_cache(cancel=self.is_cancelled):
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, t("cache_cleared", "Кэш очищен"))
                    elif self.op == "cleanup_empty":
                        from app.fsutil import remove_empty_dirs

                        self.result = remove_empty_dirs(
                            self.param,
                            cancel=self.is_cancelled,
                            progress=lambda done, total, msg: self.progress.emit(done, total, msg),
                        )
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, t("done_short", "Готово"))
                    elif self.op == "regen_video":
                        # работа идёт здесь же, в этом потоке: раньше метод
                        # запускал ещё один поток и крутил вечный while
                        total = len(self.win.catalog.video_photo_paths())
                        self.done_total = self.win._regen_video_previews(
                            lambda done, total=total: self.progress.emit(
                                done, total, t("processed_fmt", "Обработано: {done} из {total}").format(done=done, total=total)
                            ),
                            cancel=self.is_cancelled,
                        )
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, t("done_short", "Готово"))
                    self.finished_ok.emit()
                except Exception as exc:
                    self.finished_err.emit(str(exc))

            def _cancel_scan(self, root: str):
                """Отменить конкретный скан и дождаться его реальной остановки."""
                # сигнал запуска мог ещё не дойти до GUI-потока: если поставить
                # отмену раньше, _scan в начале работы сбросит её
                appear_deadline = time.monotonic() + 2.0
                while (
                    not self.win._is_scanning(root)
                    and time.monotonic() < appear_deadline
                ):
                    self.msleep(20)
                self.win._worker.request_cancel(root)
                deadline = time.monotonic() + 15.0
                while self.win._is_scanning(root) and time.monotonic() < deadline:
                    self.msleep(50)

        th = _OpThread(self, operation, param)
        # держим ссылку: без неё Python соберёт QThread, пока он ещё работает
        self._op_thread = th
        th.scanRootRequested.connect(self._scan_root)
        th.finished.connect(
            lambda th=th: setattr(self, "_op_thread", None)
            if getattr(self, "_op_thread", None) is th
            else None
        )
        th.progress.connect(
            lambda done, total, msg: self._task_queue.update_task(task_key, done, total, msg)
        )

        def _finish_task(state: str, message: str):
            self._task_queue.set_status(task_key, state)
            self._task_queue.remove_task(task_key)
            self.statusBar().showMessage(message, 8000)

        # Пересборку FTS прерывать нельзя: убираем кнопку отмены в строке очереди
        th.stage.connect(
            lambda s: self._task_queue.add_task(task_key, title, cancellable=False)
            if s == "fts"
            else None
        )
        th.finished_ok.connect(lambda: _finish_task("completed", t("task_done_fmt", "{title}: готово").format(title=title)))
        th.finished_cancelled.connect(lambda: _finish_task("cancelled", t("task_cancelled_fmt", "{title}: отменено").format(title=title)))
        if operation == "optimize":
            def _mark_optimized():
                self.settings.setValue("db/last_optimize", int(time.time()))
                self.settings.sync()

            th.finished_ok.connect(_mark_optimized)
        if operation == "regen_video":
            # этот слот подключается последним: его итог важнее общего «готово»
            th.finished_ok.connect(lambda th=th: self._after_regen_video_previews(th.done_total))
            th.finished_cancelled.connect(
                lambda th=th: self._after_regen_video_previews(th.done_total, cancelled=True)
            )
        if operation == "cleanup_empty":
            # даже при отмене уже удалённые папки нужно убрать из каталога
            def _apply_cleanup(cancelled: bool = False):
                result = getattr(th, "result", None)
                if result:
                    self._on_cleanup_finished(result[0], result[1], show_report=not cancelled)

            th.finished_ok.connect(lambda: _apply_cleanup(False))
            th.finished_cancelled.connect(lambda: _apply_cleanup(True))

        def _on_operation_error(message: str):
            _finish_task("failed", t("task_error_fmt", "{title}: ошибка").format(title=title))
            QMessageBox.critical(self, t('ui_72aecd9ad856', "Ошибка"), message)

        th.finished_err.connect(_on_operation_error)
        th.start()
