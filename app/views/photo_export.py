"""Фоновый экспорт правок фото в новый файл.

Вынесено из ``PhotoPage``: поток ничего не знает о UI, кроме Qt-сигналов,
и вызывает очищенную функцию ``app.imaging.export_edits``.
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal


class PhotoExportThread(QThread):
    """Экспортировать правки без блокировки UI-потока.

    Оригинал never не перезаписывается: ``export_edits`` сохраняет результат
    в новый файл. Отмена безопасна: temporary file удаляется в ``finally``.
    """

    progress = Signal(int)
    done = Signal(str, str, int, int)  # source path, new path, w, h
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, path, rotation, flip_h, flip_v, crop_tuple):
        super().__init__()
        self.path = path
        self.rotation = rotation
        self.flip_h = flip_h
        self.flip_v = flip_v
        self.crop_tuple = crop_tuple
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            from app.imaging import export_edits
            w, h, out = export_edits(
                self.path, self.rotation, self.flip_h, self.flip_v, self.crop_tuple,
                progress_callback=lambda p: self.progress.emit(p),
                cancel_check=lambda: self._cancel,
            )
            if self._cancel:
                self.cancelled.emit()
                return
            self.done.emit(self.path, out, w, h)
        except RuntimeError as e:
            if "cancelled" in str(e):
                self.cancelled.emit()
            else:
                self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(str(e))
