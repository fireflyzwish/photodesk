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
        if as_bool(settings().value("ml/enabled", True), True):
            QTimer.singleShot(8000, self._start_ml_index)

    def _apply_ml_enabled(self, enabled: bool):
        """Применить переключатель «Индексировать все фото через DINOv2» без рестарта."""
        if getattr(self, "_closing", False):
            return
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None:
            return
        if enabled:
            if not indexer.running:
                self._start_ml_index()
        elif indexer.running:
            indexer.stop()

    def _start_ml_index(self):
        if getattr(self, "_closing", False):
            return
        if self._ml_indexer.running:
            return
        self._task_queue.add_task(
            "ml", "ML-индексация (DINOv2)", cancellable=True, priority=TaskPriority.LOW
        )
        self._ml_indexer.start()

    def _rebuild_ml_index(self):
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None or indexer.running:
            return
        from app import onnx_embeddings as ml

        self.catalog.delete_space_embeddings(ml.SPACE)
        self._start_ml_index()

    def _stop_ml_index(self):
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is not None and not indexer.stop_and_wait(8.0):
            logger.warning("ML indexer still running at shutdown")

    def _on_ml_progress(self, done: int, total: int, text: str):
        self._task_queue.update_task("ml", done, total, text)

    def _on_ml_status(self, text: str):
        self.statusBar().showMessage(text, 8000)

    def _on_ml_finished(self, cancelled: bool):
        self._task_queue.remove_task("ml")
        state = "cancelled" if cancelled else "completed"
        self._task_queue.set_status("ml", state)
