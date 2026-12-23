"""Thumbnail request/ready helpers for MainWindow."""

from __future__ import annotations

import logging
import os

from PySide6.QtGui import QPixmap

from app.config import as_bool, as_int
from app.workers import thumb_dest_for

logger = logging.getLogger(__name__)


class MainWindowThumbMixin:
        def _thumb_cache_allowed(self, path: str) -> bool:
            """Учитывать ли настройку «Кэшировать превью видео/изображений»."""
            from app.imaging import is_video

            key = "cache/video" if is_video(path) else "cache/images"
            return as_bool(self.settings.value(key, True), True)

        def _on_thumb_requested(self, path: str, existing: str = "", size: int = 0):
            size = size or self._thumb_size_px
            cache_allowed = self._thumb_cache_allowed(path)
            photo = self.catalog.get_photo(path) or {}
            mtime = photo.get("mtime") or 0
            if not mtime:
                try:
                    mtime = int(os.stat(path).st_mtime)
                except OSError:
                    mtime = 0
            dest = thumb_dest_for(self.thumbs_dir, path, mtime, size)
            # готовый кэш нужного размера — показать сразу (если кэш включён)
            if cache_allowed and existing == dest and os.path.exists(dest):
                pm = QPixmap(dest)
                if not pm.isNull():
                    self.model.setThumb(path, dest, 0, 0, "")
                    return
            # кэш крупнее запрошенного — уменьшать из оригинала не нужно
            if cache_allowed and existing and existing != dest and os.path.exists(existing):
                pm = QPixmap(existing)
                if not pm.isNull() and max(pm.width(), pm.height()) >= size:
                    self.model.setThumb(path, existing, 0, 0, "")
                    return
            preview_pct = as_int(self.settings.value("video/preview_pct", 10), 10)
            self._worker.makeThumb(path, dest, size, preview_pct)

        def _on_thumb_ready(
            self,
            path: str,
            thumb_path: str,
            width: int = 0,
            height: int = 0,
            exif_dt: str = "",
            duration: int = 0,
        ):
            cache_allowed = self._thumb_cache_allowed(path)
            try:
                self.catalog.update_photo_meta(
                    path,
                    width or None,
                    height or None,
                    exif_dt or None,
                    thumb_path if cache_allowed else None,
                    duration=(duration or None),
                )
            except Exception:
                # БД может быть занята/недоступна — превью всё равно показываем,
                # следующий скан допишет метаданные.
                logger.debug("catalog meta update failed for %s", path, exc_info=True)
            # Update model's thumb cache (сначала подгрузить pixmap, затем при
            # выключенном кэше удалить файл — превью останется в RAM до вытеснения)
            self.model.setThumb(path, thumb_path, width, height, exif_dt)
            if not cache_allowed and thumb_path and os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError:
                    logger.debug("could not remove uncached thumb %s", thumb_path, exc_info=True)

        def _on_thumb_failed(self, path: str):
            self._failed_thumbs.add(path)

        def _on_thumb_cancelled(self, path: str):
            pass


        def _request_visible_thumbs(self):
            viewport_rect = self.grid.viewport().rect()
            if viewport_rect.isEmpty():
                return
            first = self.grid.indexAt(viewport_rect.topLeft())
            if not first.isValid():
                # точный угол часто попадает в промежуток между ячейками
                first = self.grid.indexAt(viewport_rect.center())
            if not first.isValid():
                return

            visible: list[dict] = []
            last_row = first.row()
            row = first.row()
            total = self.model.rowCount()
            while row < total:
                idx = self.model.index(row, 0)
                cell = self.grid.visualRect(idx)
                if cell.isValid() and cell.top() > viewport_rect.bottom():
                    break
                if cell.isValid() and cell.intersects(viewport_rect):
                    photo = self.model.photoAt(row)
                    if photo:
                        visible.append(photo)
                    last_row = row
                row += 1

            self.model.request_thumbs(visible)
            # Следующая страница — только когда пользователь подошёл к концу
            # списка. Раньше prefetch вызывался на каждое событие скролла, а
            # fetchMore сам себя перезапускал — в итоге грузилась вся выборка.
            if last_row >= total - 20:
                try:
                    self.model.prefetch_next()
                except Exception:
                    logger.debug("prefetch failed", exc_info=True)
