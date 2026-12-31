"""Фоновый индексатор DINOv2/DINOv3-векторов для всей библиотеки."""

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

# Потолок разрешения декодируемых изображений: DINO-модели всё равно ужимают
# изображение (DINOv2 до 256/224 px, DINOv3 до 224 px), поэтому декодировать
# full-res батчи не нужно — это главная статья RAM-пика индексатора.
MAX_DECODE_EDGE = 1024

# Частота обновления прогресса в UI во время сканирования библиотеки:
# - если просмотрено PROGRESS_EMIT_EVERY путей и прошло MIN_INTERVAL секунд;
# - либо раз в PROGRESS_EMIT_INTERVAL секунд в любом случае (длинные участки
#   уже готовых файлов без новых батчей тоже обновляют счётчик «готово»).
PROGRESS_EMIT_EVERY = 1000
PROGRESS_EMIT_MIN_INTERVAL = 0.2
PROGRESS_EMIT_INTERVAL = 0.5


def _progress_due(processed: int, last_processed: int, elapsed: float) -> bool:
    if elapsed >= PROGRESS_EMIT_INTERVAL:
        return True
    return (
        processed - last_processed >= PROGRESS_EMIT_EVERY
        and elapsed >= PROGRESS_EMIT_MIN_INTERVAL
    )


class MlIndexer(QObject):
    progressChanged = Signal(int, int, str)
    finished = Signal(bool)
    statusChanged = Signal(str)

    def __init__(self, catalog, parent=None, model_space: str | None = None):
        super().__init__(parent)
        self.catalog = catalog
        if model_space is None:
            model_space = self._default_model_space()
        self._model_space = ml.normalize_space(model_space)
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._pause.set()
        self._thread: threading.Thread | None = None
        self._running = False
        self.indexed = 0
        self.skipped = 0
        self.failed = 0

    @staticmethod
    def _default_model_space() -> str:
        try:
            cfg = settings()
            for key in ("ml/model_space", "duplicates/embedding_space"):
                raw = str(cfg.value(key, "") or "")
                spec = ml.resolve_spec(raw, None)
                if spec is not None:
                    return spec.space
        except Exception:
            pass
        return ml.DEFAULT_SPEC.space

    @property
    def model_space(self) -> str:
        return self._model_space

    @model_space.setter
    def model_space(self, space: str) -> None:
        self._model_space = ml.normalize_space(space)

    def set_model_space(self, space: str) -> None:
        self.model_space = space

    def _spec(self) -> ml.ModelSpec:
        return ml.get_spec(self._model_space)

    @property
    def running(self) -> bool:
        return self._running

    @property
    def paused(self) -> bool:
        return not self._pause.is_set()

    def start(self):
        if self._running:
            return
        spec = self._spec()
        if not ml.is_available(spec=spec):
            self.statusChanged.emit(f"Модель {spec.display_name} не найдена")
            self.finished.emit(True)
            return
        if not ml.is_readable(spec=spec):
            # файлы есть, но весы не читаются / пустые — фоновый поток бы
            # упал на загрузке сессии; сообщаем сразу и не плодим ошибок
            self.statusChanged.emit(
                f"Модель {spec.display_name} нечитаема (битый файл или нет доступа)"
            )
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

    @staticmethod
    def _version_for(spec: ml.ModelSpec) -> str:
        """Совместимость с monkeypatch-тестами старого API."""
        if spec.space == ml.DEFAULT_SPEC.space:
            try:
                return ml.model_version()
            except TypeError:
                return ml.model_version(spec=spec)
        try:
            return ml.model_version(spec=spec)
        except TypeError:
            return ml.model_version()

    @staticmethod
    def _encode(images, threads: int, spec: ml.ModelSpec):
        if spec.space == ml.DEFAULT_SPEC.space:
            return ml.encode_images(images, threads=threads)
        try:
            return ml.encode_images(images, threads=threads, spec=spec)
        except TypeError:
            return ml.encode_images(images, threads=threads)

    def _run(self):
        started = time.monotonic()
        spec = self._spec()
        try:
            cfg = settings()
            batch_size = max(1, min(64, as_int(cfg.value("ml/batch_size", 24), 24)))
            threads = max(1, min(8, as_int(cfg.value("ml/threads", 4), 4)))
            version = self._version_for(spec)
            # path → (mtime, size), для которого вектор уже посчитан. Одного
            # наличия пути мало: изменённый/перезаписанный файл обязан переиндексироваться.
            existing = self.catalog.embedding_mtimes(spec.space, version, spec.dim)
            logger.info(
                "ML-индексация (%s): версия %s, уже готово %d, batch=%d",
                spec.display_name, version, len(existing), batch_size,
            )
            pending: list[tuple[str, int, int]] = []
            processed = 0
            try:
                library_total = max(0, int(self.catalog.total_photos()))
            except Exception:
                logger.debug("не удалось получить total_photos для прогресса", exc_info=True)
                library_total = 0
            last_emit_processed = 0
            last_emit_time = time.monotonic()
            self._emit_progress(processed, library_total)
            non_images: list[str] = []

            for path in self.catalog.iter_photo_paths():
                if self._cancel.is_set():
                    break
                self._pause.wait()
                processed += 1
                flush_now = False
                if not is_image(path):
                    # видео не индексируется моделью изображений;
                    # старые записи об ошибках для них больше не актуальны
                    non_images.append(path)
                else:
                    try:
                        mtime = int(os.path.getmtime(path))
                        size = os.path.getsize(path)
                    except OSError as exc:
                        self.failed += 1
                        self._record_error(path, f"нет доступа к файлу: {exc}")
                    else:
                        # finding 3: инвалидируем по (mtime, size), а не только по mtime —
                        # перезапись на месте с сохранением mtime ловится по size.
                        if existing.get(path) == (mtime, size):
                            self.skipped += 1
                        else:
                            pending.append((path, mtime, size))
                            if len(pending) >= batch_size:
                                flush_now = True
                now = time.monotonic()
                if flush_now:
                    self._flush(pending, version, threads, spec)
                    pending.clear()
                    self._emit_progress(processed, library_total)
                    last_emit_processed = processed
                    last_emit_time = time.monotonic()
                elif _progress_due(
                    processed, last_emit_processed, now - last_emit_time
                ):
                    self._emit_progress(processed, library_total)
                    last_emit_processed = processed
                    last_emit_time = now
            if pending and not self._cancel.is_set():
                self._flush(pending, version, threads, spec)
                pending.clear()
            # финальный прогресс (в т.ч. после неполной хвостовой пачки и при
            # отмене — чтобы UI не остался со старыми числами)
            self._emit_progress(processed, library_total)
            if non_images:
                # чанками: список может содержать десятки тысяч путей
                for start in range(0, len(non_images), 500):
                    self.catalog.clear_ml_errors(non_images[start:start + 500])
            try:
                self.catalog.prune_ml_errors()
            except Exception:
                logger.debug("не удалось подчистить таблицу ml_errors", exc_info=True)
            logger.info(
                "ML-индексация (%s) завершена за %.1f с: %d новых, %d готово, %d ошибок",
                spec.display_name, time.monotonic() - started,
                self.indexed, self.skipped, self.failed,
            )
            self.statusChanged.emit(
                f"ML-векторов ({spec.display_name}): {self.indexed + self.skipped}, ошибок: {self.failed}"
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

    def _progress_text(self) -> str:
        text = f"{self.indexed} новых · {self.skipped} готово"
        if self.failed:
            text += f" · ошибок: {self.failed}"
        return text

    def _emit_progress(self, processed: int, library_total: int) -> None:
        done = max(0, int(processed))
        total = max(int(library_total), done)
        self.progressChanged.emit(done, total, self._progress_text())

    def _record_errors(self, items: list[tuple[str, str]]):
        """Пакетная запись ошибок декодирования (один commit на пачку)."""
        if not items:
            return
        try:
            self.catalog.record_ml_errors(items)
        except Exception:
            logger.debug("не удалось записать пакет ошибок ML (%d)", len(items), exc_info=True)

    def _flush(self, pending: list[tuple[str, int, int]], version: str, threads: int, spec: ml.ModelSpec | None = None):
        from PIL import Image, ImageOps

        if spec is None:
            spec = self._spec()
        good: list[tuple[str, int, int]] = []
        images = []
        decode_errors: list[tuple[str, str]] = []
        for path, mtime, size in pending:
            try:
                with Image.open(path) as opened:
                    img = ImageOps.exif_transpose(opened)
                    # срез разрешения до инференса: модели сами ужимают до
                    # 224/256 px, поэтому full-res батч не нужен.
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
            vectors = self._encode(images, threads, spec)
        except Exception as exc:
            logger.warning("ML: не удалось вычислить векторы (%s) для %d файлов", spec.display_name, len(images))
            for path, _mtime, _size in good:
                self.failed += 1
                self._record_error(path, f"ошибка модели: {type(exc).__name__}: {exc}")
            return
        rows = [
            (
                path, spec.space, spec.model_id, version, spec.dim, mtime, size,
                vector.astype("float32").tobytes(),
            )
            for (path, mtime, size), vector in zip(good, vectors, strict=False)
        ]
        self.catalog.upsert_embeddings(rows)
        self.catalog.clear_ml_errors([path for path, _mtime, _size in good])
        self.indexed += len(rows)
