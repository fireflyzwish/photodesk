"""Фоновый индексатор DINOv2-векторов для всей библиотеки."""

from __future__ import annotations

import logging
import os
import threading
import time

from PySide6.QtCore import QObject, Signal

from app import onnx_embeddings as ml
from app.config import as_int, settings
from app.imaging import is_image

logger = logging.getLogger(__name__)

# Потолок разрешения декодируемых изображений: DINOv2 всё равно ужимает
# короткую сторону до 518 px и обрезает по центру, поэтому декодировать
# full-res батчи не нужно — это главная статья RAM-пика индексатора.
# 1024 по длинной стороне с запасом больше 518, на поле зрения не сказывается.
MAX_DECODE_EDGE = 1024


class MlIndexer(QObject):
    progressChanged = Signal(int, int, str)
    finished = Signal(bool)
    statusChanged = Signal(str)

    def __init__(self, catalog, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._pause.set()
        self._thread: threading.Thread | None = None
        self._running = False
        self.indexed = 0
        self.skipped = 0
        self.failed = 0

    @property
    def running(self) -> bool:
        return self._running

    @property
    def paused(self) -> bool:
        return not self._pause.is_set()

    def start(self):
        if self._running:
            return
        if not ml.is_available():
            self.statusChanged.emit("Модель DINOv2 не найдена")
            self.finished.emit(True)
            return
        if not ml.is_readable():
            # файлы есть, но весы не читаются / пустые — фоновый поток бы
            # упал на загрузке сессии; сообщаем сразу и не плодим ошибок
            self.statusChanged.emit("Модель DINOv2 нечитаема (битый файл или нет доступа)")
            self.finished.emit(True)
            return
        self._cancel.clear()
        self._pause.set()
        self._running = True
        self.indexed = self.skipped = self.failed = 0
        self._thread = threading.Thread(target=self._run, name="ml-indexer", daemon=True)
        self._thread.start()

    def stop(self):
        self._cancel.set()
        self._pause.set()

    def stop_and_wait(self, timeout: float = 10.0) -> bool:
        self.stop()
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def pause(self):
        self._pause.clear()

    def resume(self):
        self._pause.set()

    def _run(self):
        started = time.monotonic()
        try:
            cfg = settings()
            batch_size = max(1, min(64, as_int(cfg.value("ml/batch_size", 24), 24)))
            threads = max(1, min(8, as_int(cfg.value("ml/threads", 4), 4)))
            version = ml.model_version()
            # path → mtime, для которого вектор уже посчитан. Одного наличия
            # пути мало: изменённый/перезаписанный файл обязан переиндексироваться.
            existing = self.catalog.embedding_mtimes(ml.SPACE, version, ml.DIM)
            logger.info(
                "ML-индексация: версия %s, уже готово %d, batch=%d",
                version, len(existing), batch_size,
            )
            pending: list[tuple[str, int, int]] = []
            total = 0
            non_images: list[str] = []

            for path in self.catalog.iter_photo_paths():
                if self._cancel.is_set():
                    break
                self._pause.wait()
                total += 1
                if not is_image(path):
                    # видео не индексируется моделью изображений;
                    # старые записи об ошибках для них больше не актуальны
                    non_images.append(path)
                    continue
                try:
                    mtime = int(os.path.getmtime(path))
                    size = os.path.getsize(path)
                except OSError as exc:
                    self.failed += 1
                    self._record_error(path, f"нет доступа к файлу: {exc}")
                    continue
                # finding 3: инвалидируем по (mtime, size), а не только по mtime —
                # перезапись на месте с сохранением mtime ловится по size.
                if existing.get(path) == (mtime, size):
                    self.skipped += 1
                    continue
                pending.append((path, mtime, size))
                if len(pending) >= batch_size:
                    self._flush(pending, version, threads)
                    pending.clear()
                    self.progressChanged.emit(
                        self.indexed, total, f"{self.indexed} новых · {self.skipped} готово"
                    )
            if pending and not self._cancel.is_set():
                self._flush(pending, version, threads)
            if non_images:
                # чанками: список может содержать десятки тысяч путей
                for start in range(0, len(non_images), 500):
                    self.catalog.clear_ml_errors(non_images[start:start + 500])
            logger.info(
                "ML-индексация завершена за %.1f с: %d новых, %d готово, %d ошибок",
                time.monotonic() - started, self.indexed, self.skipped, self.failed,
            )
            self.statusChanged.emit(
                f"ML-векторов: {self.indexed + self.skipped}, ошибок: {self.failed}"
            )
        except Exception:
            logger.exception("ML indexing failed")
            self.statusChanged.emit("Ошибка ML-индексации — см. photodesk.log")
        finally:
            self._running = False
            self.finished.emit(self._cancel.is_set())

    def _record_error(self, path: str, reason: str):
        try:
            self.catalog.record_ml_error(path, reason)
        except Exception:
            logger.debug("не удалось записать ошибку ML для %s", path, exc_info=True)

    def _record_errors(self, items: list[tuple[str, str]]):
        """Пакетная запись ошибок декодирования (один commit на пачку)."""
        if not items:
            return
        try:
            self.catalog.record_ml_errors(items)
        except Exception:
            logger.debug("не удалось записать пакет ошибок ML (%d)", len(items), exc_info=True)

    def _flush(self, pending: list[tuple[str, int, int]], version: str, threads: int):
        from PIL import Image, ImageOps

        good: list[tuple[str, int, int]] = []
        images = []
        decode_errors: list[tuple[str, str]] = []
        for path, mtime, size in pending:
            try:
                with Image.open(path) as opened:
                    img = ImageOps.exif_transpose(opened)
                    # срез разрешения до инференса: модель сама ужимает до 518 px,
                    # так что full-res батч не нужен — основной прирост RAM.
                    img.thumbnail((MAX_DECODE_EDGE, MAX_DECODE_EDGE), Image.Resampling.BILINEAR)
                    images.append(img.convert("RGB"))
                good.append((path, mtime, size))
            except Exception as exc:
                self.failed += 1
                decode_errors.append((path, f"{type(exc).__name__}: {exc}"))
        if decode_errors:
            self._record_errors(decode_errors)
        if not images:
            return
        try:
            vectors = ml.encode_images(images, threads=threads)
        except Exception as exc:
            logger.warning("ML: не удалось вычислить векторы для %d файлов", len(images))
            for path, _mtime, _size in good:
                self.failed += 1
                self._record_error(path, f"ошибка модели: {type(exc).__name__}: {exc}")
            return
        rows = [
            (
                path, ml.SPACE, ml.MODEL_ID, version, ml.DIM, mtime, size,
                vector.astype("float32").tobytes(),
            )
            for (path, mtime, size), vector in zip(good, vectors, strict=False)
        ]
        self.catalog.upsert_embeddings(rows)
        self.catalog.clear_ml_errors([path for path, _mtime, _size in good])
        self.indexed += len(rows)
