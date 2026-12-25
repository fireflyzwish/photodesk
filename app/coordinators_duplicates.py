"""Оркестрация страницы «Поиск дубликатов» в главном окне.

Вынесено из ``MainWindow``: ленивое создание страницы дубликатов,
возврат к предыдущей странице, «показать папку в библиотеке» и
постобработка удалённых дубликатов (чистка каталога и пустых папок).
"""

from __future__ import annotations

import logging
import os

from app.fsutil import remove_empty_parents
from app.i18n import t
from app.mixins_base import MixinBase

logger = logging.getLogger(__name__)


class DuplicatesCoordinatorMixin(MixinBase):
    def _open_duplicates(self):
        """Сервис → Поиск дубликатов: страница в главном окне (как в digiKam)."""
        from app.views.duplicates import DuplicatesPage

        if self._dup_page is None:
            page = DuplicatesPage(
                self.catalog,
                self.thumbs_dir,
                current_folder=self._current_folder,
                parent=self,
            )
            page.backRequested.connect(self._close_duplicates)
            page.folderRequested.connect(self._show_duplicates_folder)
            page.photosDeleted.connect(self._on_duplicates_deleted)
            page.photosMoved.connect(self._on_duplicates_moved)
            self._dup_phase = ""
            page._new_ctrl.phaseChanged.connect(self._on_dup_phase)
            page._new_ctrl.progressChanged.connect(self._on_dup_progress)
            page._new_ctrl.finished.connect(lambda _c: self._task_queue.remove_task("duplicates"))
            page.searchingChanged.connect(lambda _s: self._refresh_hash_pause_state())
            # Меню «Просмотр» меняет глобальное состояние; дубликаты обязаны
            # реагировать на него так же, как основная лента.
            self.app_state.thumbSizeChanged.connect(page.set_thumb_size)
            self.app_state.sortChanged.connect(page.set_sort)
            page.set_sort(self._sort, self._sort_desc)
            page.set_thumb_size(self._thumb_size_key)
            self._dup_page = page
            self.pages.addWidget(page)
        # Папка могла смениться после первого открытия страницы — иначе
        # область «Папка: …» и поиск по ней оставались бы от старого захода.
        self._dup_page.set_current_folder(self._current_folder)
        try:
            from app.config import settings as get_settings
            mode = str(get_settings().value("duplicates/view_mode", "normal"))
            if mode in ("normal", "compare"):
                self._dup_page._viewer.set_view_mode(mode)
        except Exception:
            logger.debug("duplicates view mode apply failed", exc_info=True)
        if self.pages.currentWidget() is not self._dup_page:
            self._page_before_dup = self.pages.currentWidget()
        self.pages.setCurrentWidget(self._dup_page)
        self._show_duplicates_queue()

    def _close_duplicates(self):
        if self._dup_page is not None:
            self._dup_page._stop_search()
            from PySide6.QtCore import QCoreApplication
            QCoreApplication.processEvents()
        # На странице дубликатов могли менять оценки/теги/файлы — сбрасываем
        # кэш поиска и обновляем бейджи на карточках библиотеки.
        self._invalidate_search_cache()
        try:
            self.model.refresh_metadata()
            self.tag_panel.refresh()
        except Exception:
            logger.debug("refresh metadata after duplicates failed", exc_info=True)
        if self._page_before_dup is not None:
            self.pages.setCurrentWidget(self._page_before_dup)
        else:
            self.pages.setCurrentIndex(0)
        self._show_duplicates_queue()

    def _show_duplicates_folder(self, folder: str):
        """«Показать в библиотеке» из дубликатов: вернуться и открыть папку."""
        self._close_duplicates()
        if folder and os.path.isdir(folder):
            self._load_folder(folder, scan=False)

    def _on_duplicates_deleted(self, paths: list[str]):
        """После удаления дубликатов: убрать пустые папки и обновить ленту."""
        paths = [p for p in (paths or []) if p]
        # remove_photos сам чистит рейтинги/хеши/semantic/embeddings и
        # пересчитывает счётчики; повторный remove_photo здесь уводил
        # photo_count папок в минус.
        if paths:
            try:
                self.catalog.remove_photos(paths)
            except Exception:
                logger.debug("duplicates delete cleanup failed", exc_info=True)
        roots = [r["path"] for r in self.catalog.list_roots()]
        sources = sorted({os.path.dirname(os.path.normpath(p)) for p in paths})
        removed, _failed = (
            remove_empty_parents(sources, roots) if sources and roots else ([], [])
        )
        if removed:
            try:
                self.catalog.drop_folders(removed)
            except Exception:
                logger.debug("drop_folders failed after duplicates delete", exc_info=True)
        msg = f"В Корзину: {len(paths)}"
        if removed:
            msg += f", удалено пустых папок: {len(removed)}"
        if paths or removed:
            self.statusBar().showMessage(msg, 8000)
        self._refresh_after_duplicates_change()

    def _on_duplicates_moved(self, paths: list[str]):
        """Файлы перенесены со страницы дубликатов (не удалены!)."""
        moved = [p for p in (paths or []) if p]
        if not moved:
            return
        self._refresh_after_duplicates_change()
        self.statusBar().showMessage(
            t("moved_files_count_fmt", "Перемещено файлов: {count}").format(count=len(moved)),
            8000,
        )

    def _refresh_after_duplicates_change(self):
        """Обновить библиотеку после удаления/переноса на странице дубликатов."""
        self._invalidate_search_cache()
        try:
            self.model.refresh_metadata()
            self.tag_panel.refresh()
        except Exception:
            logger.debug("refresh metadata after duplicates change failed", exc_info=True)
        self._rebuild_tree()
        # открытая папка могла исчезнуть — вернуться к обзору
        if self._current_folder and not os.path.isdir(self._current_folder):
            self._current_folder = None
        if self._current_folder:
            self._reload_current_folder()
        elif self._search_text.strip():
            self._on_search(self._search_text)
        elif self._current_tag or self._all_tags_view:
            self._on_tag_selected(self._current_tag)
        else:
            self._load_overview()
