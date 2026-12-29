"""Подключение ML-индексатора к MainWindow: очередь задач, настройки, shutdown."""

from __future__ import annotations

import logging

from PySide6.QtCore import QTimer

from app.config import as_bool, settings
from app.mixins_base import MixinBase
from app.ml_indexer import MlIndexer
from app.ui.task_queue import TaskPriority

logger = logging.getLogger(__name__)


class MLCoordinatorMixin(MixinBase):
    def _install_ml_indexer(self):
        self._ml_indexer = MlIndexer(self.catalog, self)
        self._ml_indexer.progressChanged.connect(self._on_ml_progress)
        self._ml_indexer.statusChanged.connect(self._on_ml_status)
        self._ml_indexer.finished.connect(self._on_ml_finished)
        self._ml_rescan_requested = False
        self._ml_active = False
        if as_bool(settings().value("ml/enabled", True), True):
            QTimer.singleShot(8000, self._start_ml_index)

    def _ml_enabled(self) -> bool:
        return as_bool(settings().value("ml/enabled", True), True)

    def _request_ml_index_update(self):
        """Доиндексировать новые/изменённые фото после скана или экспорта."""
        if getattr(self, "_closing", False) or not self._ml_enabled():
            return
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None:
            return
        from app import onnx_embeddings as ml

        if not (ml.is_available() and ml.is_readable()):
            return
        if self._ml_active or indexer.running:
            # Текущий проход уже идёт: после него нужен ещё один, иначе новые
            # строки могли не попасть в уже начатый обход.
            self._ml_rescan_requested = True
            return
        self._ml_rescan_requested = False
        self._start_ml_index()

    def _apply_ml_enabled(self, enabled: bool):
        """Применить переключатель «Индексировать все фото через DINOv2» без рестарта."""
        if getattr(self, "_closing", False):
            return
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None:
            return
        if enabled:
            self._ml_rescan_requested = False
            if not self._ml_active and not indexer.running:
                self._start_ml_index()
        else:
            self._ml_rescan_requested = False
            if indexer.running:
                indexer.stop()

    def _start_ml_index(self):
        if getattr(self, "_closing", False):
            return
        if not self._ml_enabled():
            return
        if self._ml_active or self._ml_indexer.running:
            return
        self._ml_active = True
        self._task_queue.add_task(
            "ml", "ML-индексация (DINOv2)",
            cancellable=True, pausable=True, priority=TaskPriority.LOW,
        )
        self._ml_indexer.start()

    def _rebuild_ml_index(self):
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None or self._ml_active or indexer.running:
            return
        if not self._ml_enabled():
            return
        from app import onnx_embeddings as ml

        self.catalog.delete_space_embeddings(ml.SPACE)
        self._ml_rescan_requested = False
        self._start_ml_index()

    def _stop_ml_index(self):
        self._ml_rescan_requested = False
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is not None and not indexer.stop_and_wait(15.0):
            logger.warning("ML indexer still running at shutdown")

    def _on_ml_progress(self, done: int, total: int, text: str):
        self._task_queue.update_task("ml", done, total, text)

    def _on_ml_status(self, text: str):
        self.statusBar().showMessage(text, 8000)

    def _on_ml_finished(self, cancelled: bool):
        self._ml_active = False
        rescan = bool(self._ml_rescan_requested) and not cancelled
        self._ml_rescan_requested = False
        self._task_queue.remove_task("ml")
        state = "cancelled" if cancelled else "completed"
        self._task_queue.set_status("ml", state)
        # Скан мог завершиться, пока индексатор был занят: доиндексируем новые
        # строки отдельным проходом (MlIndexer сам пропустит уже готовые).
        if (
            rescan
            and not cancelled
            and not getattr(self, "_closing", False)
            and self._ml_enabled()
        ):
            from app import onnx_embeddings as ml

            if ml.is_available() and ml.is_readable():
                self._start_ml_index()
