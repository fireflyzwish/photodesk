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
    def _ml_model_space(self) -> str:
        """Пространство нейро-поиска: явное ml/model_space или выбранные признаки."""
        from app import onnx_embeddings as ml

        cfg = settings()
        saved = str(cfg.value("ml/model_space", "") or "")
        spec = ml.resolve_spec(saved, None)
        if spec is not None:
            return spec.space
        feature = str(cfg.value("duplicates/embedding_space", "") or "")
        spec = ml.resolve_spec(feature, None)
        if spec is not None:
            return spec.space
        return ml.DEFAULT_SPEC.space

    def _install_ml_indexer(self):
        self._ml_indexer = MlIndexer(
            self.catalog, self, model_space=self._ml_model_space()
        )
        self._ml_indexer.progressChanged.connect(self._on_ml_progress)
        self._ml_indexer.statusChanged.connect(self._on_ml_status)
        self._ml_indexer.finished.connect(self._on_ml_finished)
        self._ml_rescan_requested = False
        self._ml_restart_requested = False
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

        spec = ml.get_spec(self._ml_model_space())
        if not (ml.is_available(spec=spec) and ml.is_readable(spec=spec)):
            return
        if self._ml_active or indexer.running:
            # Текущий проход уже идёт: после него нужен ещё один, иначе новые
            # строки могли не попасть в уже начатый обход.
            self._ml_rescan_requested = True
            return
        self._ml_rescan_requested = False
        self._start_ml_index()

    def _apply_ml_enabled(self, enabled: bool):
        """Применить переключатель «Фоново индексировать библиотеку» без рестарта."""
        if getattr(self, "_closing", False):
            return
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None:
            return
        if enabled:
            self._ml_rescan_requested = False
            self._ml_restart_requested = False
            if not self._ml_active and not indexer.running:
                self._start_ml_index()
        else:
            self._ml_rescan_requested = False
            self._ml_restart_requested = False
            if indexer.running:
                indexer.stop()

    def _start_ml_index(self):
        if getattr(self, "_closing", False):
            return
        if not self._ml_enabled():
            return
        if self._ml_active or self._ml_indexer.running:
            return
        from app import onnx_embeddings as ml

        spec = ml.get_spec(self._ml_model_space())
        setter = getattr(self._ml_indexer, "set_model_space", None)
        if callable(setter):
            setter(spec.space)
        self._ml_active = True
        self._task_queue.add_task(
            "ml", f"ML-индексация ({spec.display_name})",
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

        spec = ml.get_spec(self._ml_model_space())
        setter = getattr(indexer, "set_model_space", None)
        if callable(setter):
            setter(spec.space)
        self.catalog.delete_space_embeddings(spec.space)
        self._ml_rescan_requested = False
        self._start_ml_index()

    def _apply_ml_model_space(self, space: str):
        """Сменить пространство индексатора после выбора другой DINO-модели."""
        from app import onnx_embeddings as ml

        spec = ml.resolve_spec(space, None)
        if spec is None or getattr(self, "_closing", False):
            return
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is None:
            return
        setter = getattr(indexer, "set_model_space", None)
        if not self._ml_enabled():
            if callable(setter):
                setter(spec.space)
            return
        if self._ml_active or indexer.running:
            current = getattr(indexer, "model_space", None)
            if current != spec.space:
                # Модель сменили во время индексации: не ждём, пока DINOv2
                # доиндексирует всю библиотеку — отменяем текущий проход,
                # а после его остановки _on_ml_finished запустит новую модель.
                self._ml_rescan_requested = False
                self._ml_restart_requested = True
                stopper = getattr(indexer, "stop", None)
                if callable(stopper):
                    stopper()
            return
        if callable(setter):
            setter(spec.space)
        self._ml_rescan_requested = False
        self._ml_restart_requested = False
        self._start_ml_index()

    def _stop_ml_index(self):
        self._ml_rescan_requested = False
        self._ml_restart_requested = False
        indexer = getattr(self, "_ml_indexer", None)
        if indexer is not None and not indexer.stop_and_wait(15.0):
            logger.warning("ML indexer still running at shutdown")

    def _on_ml_progress(self, done: int, total: int, text: str):
        self._task_queue.update_task("ml", done, total, text)

    def _on_ml_status(self, text: str):
        self.statusBar().showMessage(text, 8000)

    def _on_ml_finished(self, cancelled: bool):
        self._ml_active = False
        restart = bool(getattr(self, "_ml_restart_requested", False))
        self._ml_restart_requested = False
        rescan = (bool(self._ml_rescan_requested) and not cancelled) or restart
        self._ml_rescan_requested = False
        self._task_queue.remove_task("ml")
        state = "cancelled" if cancelled else "completed"
        self._task_queue.set_status("ml", state)
        wal_cb = getattr(self, "_schedule_wal_checkpoint", None)
        if callable(wal_cb):
            wal_cb()
        # Скан мог завершиться, пока индексатор был занят: доиндексируем новые
        # строки отдельным проходом (MlIndexer сам пропустит уже готовые).
        if (
            rescan
            and (not cancelled or restart)
            and not getattr(self, "_closing", False)
            and self._ml_enabled()
        ):
            from app import onnx_embeddings as ml

            spec = ml.get_spec(self._ml_model_space())
            if ml.is_available(spec=spec) and ml.is_readable(spec=spec):
                self._start_ml_index()
