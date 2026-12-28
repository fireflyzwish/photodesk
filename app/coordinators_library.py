"""Управление состоянием библиотеки: папка, тег, сортировка, поиск, размер эскизов.

Вынесено из ``MainWindow`` на этапе 3 архитектурного рефакторинга.
Все мутации проходят через property-прокси на ``AppState`` (этап 2).
"""

from __future__ import annotations

import logging
import os

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QApplication

logger = logging.getLogger(__name__)

from app import feed as feed_mod
from app.i18n import t
from app.mixins_base import MixinBase
from app.views.photo_grid import thumb_size_px


class LibraryStateMixin(MixinBase):
    def _set_folder_sort(self, key: str):
        """Сортировка папок из меню «Вид → Папки» (+ сохранение в настройках)."""
        if key not in ("name", "count", "size", "date"):
            key = "name"
        self._folder_sort = key
        self.settings.setValue("folder_sort", key)
        self.settings.sync()
        for k, act in self._folder_sort_actions.items():
            act.setChecked(k == key)
        self._refresh_tree_counts()
    def _set_folder_sort_dir(self, desc: bool):
        """Направление сортировки папок из меню «Вид → Папки»."""
        self._folder_sort_desc = desc
        self.settings.setValue("folder_sort_dir", "desc" if desc else "asc")
        self.settings.sync()
        self._folder_asc_act.setChecked(not desc)
        self._folder_desc_act.setChecked(desc)
        self._refresh_tree_counts()
    def _load_overview(self):
        if self._closing:
            return
        if getattr(self, "_start_page_active", False) and not self._user_navigated:
            # страница старта: никакой фоновый вызов не должен открыть сетку
            return
        self._user_navigated = True
        self._start_page_active = False
        self._current_folder = None
        self._current_tag = ""
        self._all_tags_view = False
        self._search_text = ""
        self._search_ctrl.cancel()
        self._clear_search_field()
        self._clear_tree_selection()
        self.tag_panel.selectTagSilently("")
        self._panel_title.setText(t("all_photos", "Все фото"))
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        self._update_scan_indicator()
        self._lib_ctrl.load_overview(self._sort, self._sort_desc, self._min_rating)
    def _back_to_all_folders(self):
        """Вернуться из папки/тега/поиска к обзору «Все папки»."""
        self._user_navigated = True
        self._start_page_active = False
        self._search_text = ""
        if hasattr(self, "search"):
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        self._load_overview()
    def _clear_search_field(self):
        search = getattr(self, "search", None)
        if search is not None and search.text():
            search.blockSignals(True)
            search.clear()
            search.blockSignals(False)

    def _clear_tree_selection(self):
        self.tree.clearSelection()
        self.tree.setCurrentIndex(QModelIndex())
    def _update_stats_label(self):
        photos = self.model.photoList()
        if not photos:
            self.stats_label.setText("")
            return
        text = feed_mod.stats_text(photos, self._view_elapsed)
        total = self.model.totalCount()
        if total > len(photos):
            text = f"{text}  ·  {t('loaded_part', 'загружено {} из {}').format(len(photos), total)}"
        self.stats_label.setText(text)
    def _update_scan_indicator(self):
        if self._reading_dirs:
            self._scan_lbl.setText(t('reading_folder', 'Чтение папки…'))
        elif self._scanning_roots_snapshot():
            roots = ", ".join(sorted(self._scanning_roots_snapshot()))
            self._scan_lbl.setText(t('scanning_roots', 'Сканирование: {}').format(roots))
        elif self._last_scan_done:
            self._scan_lbl.setText(t("scan_finished", "Сканирование завершено: {}").format(self._last_scan_done))
        else:
            self._scan_lbl.setText("")
    def _on_folder_selected(self, path: str):
        if self._closing:
            return
        # Флаг выставляется в FolderTree.mousePressEvent/keyPressEvent.
        # QApplication.mouseButtons() к currentChanged уже равен NoButton,
        # поэтому раньше клик по папке на стартовой странице игнорировался.
        user_click = (
            bool(getattr(self.tree, "_user_action_pending", False))
            or QApplication.mouseButtons() != Qt.MouseButton.NoButton
        )
        from_tree = bool(getattr(self.tree, "_emitting_from_tree", False))
        # Игнорируем только фоновый/программный выбор из самого дерева.
        # Прямой вызов _on_folder_selected() (скрипты, открытие папки) —
        # всегда намеренное действие и должен работать и на стартовой.
        if (
            getattr(self, "_start_page_active", False)
            and not self._user_navigated
            and from_tree
            and not user_click
        ):
            import traceback
            logger.warning(
                "Игнорирую автоматический выбор папки %s на стартовой: %s",
                path, "".join(traceback.format_stack(limit=6)),
            )
            return
        if user_click:
            self._start_page_active = False
        self._user_navigated = True
        self._start_page_active = False
        self._current_folder = path
        self._current_tag = ""
        self._all_tags_view = False
        self._search_text = ""
        self._clear_search_field()
        self.tag_panel.selectTagSilently("")
        self._panel_title.setText(os.path.basename(os.path.normpath(path)) or path)
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        tree_mode = getattr(self.tree, "mode", "tree")
        if tree_mode == "rating":
            self._lib_ctrl.load_rated(path, self._sort, self._sort_desc, self._min_rating)
            return
        if tree_mode == "tag":
            self._lib_ctrl.load_tagged(path, self._sort, self._sort_desc, self._min_rating)
            return
        self._lib_ctrl.on_folder_selected(path, self._sort, self._sort_desc, self._min_rating)
    def _load_folder(self, path: str, scan: bool = True):
        """Показать папку из базы и (по умолчанию) обновить её быстрым сканом."""
        self._on_folder_selected(path)
        if not scan:
            return
        if path in self._reading_dirs:
            return
        self._reading_dirs.add(path)
        self._scan_lbl.setText(t('reading_folder', 'Чтение папки…'))
        # Trigger a fast scan (full=False)
        self._scan_root(path, full=False, select=False)
    def _on_tag_selected(self, tag: str):
        if self._closing:
            return
        self._user_navigated = True
        self._start_page_active = False
        self._current_tag = tag
        self._current_folder = None
        self._search_text = ""
        self._clear_search_field()
        if tag:
            self._all_tags_view = False
            title = t("tag_title_fmt", "Тег: {tag}").format(tag=tag)
            self.statusBar().showMessage(title, 5000)
        else:
            self._all_tags_view = True
            title = t("all_tags", "Все теги")
            self.statusBar().showMessage(t("all_tags_hint", "Все теги: только помеченные фото"), 5000)
        self._panel_title.setText(title)
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        self._lib_ctrl.on_tag_selected(tag, self._sort, self._sort_desc, self._all_tags_view, self._min_rating)
    def _on_tags_changed(self):
        # перерисовать дерево тегов и бейджи тегов на карточках
        self.tag_panel.refresh()
        self._invalidate_search_cache()
        self.model.refresh_metadata()
        # активный тег мог быть удалён/переименован — вернуться к обзору
        if self._current_tag:
            names = {name for name, _count in self.catalog.list_tags()}
            if self._current_tag not in names:
                self._current_tag = ""
                self._all_tags_view = False
                self.tag_panel.selectTagSilently("")
                self._load_overview()
                return
        # поиск ищет и по тегам — после переименования/удаления тега
        # результаты нужно пересчитать (кэш уже сброшен выше)
        if self._search_text.strip():
            self._refresh_current_view()
    def _reload_current_folder(self):
        """Перечитать фото открытой папки, сохранив состояние поиска/тегов."""
        if self._closing or not self._current_folder:
            return
        self._lib_ctrl.reload_current_folder(self._sort, self._sort_desc, self._min_rating)
    def _on_search_text_changed(self, text: str):
        self._search_text = text
        # Пустое поле — мгновенно выходим из поиска, не дожидаясь дебаунса
        if not text.strip():
            self._search_timer.stop()
            self._flush_search()
        else:
            # Поиск — осознанный уход со стартовой страницы; иначе после
            # очистки поля _load_overview() игнорируется защитой стартовой
            # страницы и результаты поиска/заголовок «Поиск: …» не сбрасываются.
            self._user_navigated = True
            self._start_page_active = False
            self._search_timer.start()
    def _on_search_debounce_elapsed(self):
        """Пауза после ввода истекла — выполнить поиск без второй задержки."""
        self._flush_search(immediate=True)

    def _flush_search(self, immediate: bool = False):
        self._search_timer.stop()
        text = self._search_text.strip()
        if not text:
            self._search_folders = set()
            self._search_match_counts = {}
            self._load_overview()
            self._rebuild_tree()
            return
        # Прямой вызов (скрипты/Enter) тоже выводит со стартовой страницы
        self._user_navigated = True
        self._start_page_active = False
        self._current_folder = None
        self._current_tag = ""
        self._all_tags_view = False
        self.tag_panel.selectTagSilently("")
        self._clear_tree_selection()
        self._panel_title.setText(t("search_title_fmt", "Поиск: {text}").format(text=text))
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        if immediate:
            self._search_ctrl.run_now(text, self._sort, self._sort_desc, self._min_rating)
        else:
            self._search_ctrl.schedule(text, self._sort, self._sort_desc, self._min_rating)
    def _on_search(self, text: str):
        """Совместимость: делегирует в контроллер."""
        self._search_text = (text or "").strip()
        self._flush_search()
    def _on_size_slider(self, value: int):
        keys = ("small", "medium", "large", "huge")
        self._set_thumb_size(keys[value])
    def _apply_tagged_view(self, title, photos):
        """Показать фото с тегами (все или в выбранной папке)."""
        if self._closing:
            return
        self._search_text = ""
        self._current_tag = ""
        self._all_tags_view = False
        self.stack.setCurrentWidget(self.grid)
        self.model.setPhotos(photos)
        self.model.setSections({})
        self._panel_title.setText(title)
        self.stats_bar.show()
        self._update_stats_label()

    def _on_photo_rated(self):
        """Оценка изменилась — обновляем динамическое дерево оценённых папок."""
        self._invalidate_search_cache()
        tree_mode = getattr(self.tree, "mode", "tree")
        viewer_open = (
            getattr(self, "pages", None) is not None
            and self.pages.currentWidget() is getattr(self, "photo_page", None)
        )
        if tree_mode != "rating":
            # Оценка может включить/исключить фото при активном фильтре.
            # Не сбрасываем модель под открытым просмотрщиком.
            if viewer_open and self._min_rating > 0:
                self._library_refresh_pending = True
            return
        self._rebuild_tree()
        if viewer_open:
            self._library_refresh_pending = True
            return
        self._lib_ctrl.load_rated(self._current_folder, self._sort, self._sort_desc, self._min_rating)

    def _apply_rated_view(self, title, photos):
        """Показать оценённые фото (все или в выбранной папке)."""
        if self._closing:
            return
        self._search_text = ""
        self._current_tag = ""
        self._all_tags_view = False
        self.stack.setCurrentWidget(self.grid)
        self.model.setPhotos(photos)
        self.model.setSections({})
        self._panel_title.setText(title)
        self.stats_bar.show()
        self._update_stats_label()

    def _rate_selected(self, stars: int):
        """Оценить выделенные фото от 1 до 10 звёзд (0 — без оценки)."""
        paths = self._selected_photo_paths()
        if not paths:
            self.statusBar().showMessage(
                t("select_photos_to_rate", "Выделите фото, чтобы поставить оценку"), 5000
            )
            return
        for path in paths:
            self.catalog.set_rating(path, stars)
        self._invalidate_search_cache()
        self.model.refresh_metadata(paths)
        self._refresh_current_view()
        label = t("prop_no_rating", "без оценки") if not stars else t("rating_of_10", "{stars} из 10").format(stars=stars)
        self.statusBar().showMessage(t("rating_status_fmt", "Оценка: {label}").format(label=label), 5000)

    def _set_thumb_size(self, key: str, refresh: bool = True):
        if key not in ("small", "medium", "large", "huge"):
            return
        self._thumb_size_key = key
        self.settings.setValue("thumb_size", key)
        self.settings.sync()
        self._thumb_size_px = thumb_size_px(key)
        self.model.thumb_size = self._thumb_size_px
        self.grid.setCardSize(key)
        act = getattr(self, "_size_actions", {}).get(key)
        if act is not None:
            act.setChecked(True)
        self.size_slider.blockSignals(True)
        self.size_slider.setValue(("small", "medium", "large", "huge").index(key))
        self.size_slider.blockSignals(False)
        if refresh:
            self.model.thumb_cache.clear()
            self._request_visible_thumbs()
    def _set_sort(self, key: str):
        self._sort = key
        self.settings.setValue("sort", key)
        self.settings.sync()
        self._refresh_current_view()
    def _set_sort_dir(self, desc: bool):
        self._sort_desc = desc
        self.settings.setValue("sort_dir", "desc" if desc else "asc")
        self.settings.sync()
        self._refresh_current_view()
    def _set_min_rating(self, value: int):
        """Фильтр по минимальной оценке (0 — без фильтра)."""
        try:
            value = int(value or 0)
        except (TypeError, ValueError):
            value = 0
        value = max(0, min(10, value))
        if value == self._min_rating:
            return
        self._min_rating = value
        self.settings.setValue("min_rating", value)
        self.settings.sync()
        self._refresh_current_view()
    def _refresh_current_view(self):
        """Перечитать текущий вид с новой сортировкой (всё — в фоне)."""
        if self.stack.currentWidget() is not self.grid:
            return
        tree_mode = getattr(self.tree, "mode", "tree")
        if tree_mode == "rating":
            self._lib_ctrl.load_rated(self._current_folder, self._sort, self._sort_desc, self._min_rating)
            return
        if tree_mode == "tag":
            self._lib_ctrl.load_tagged(self._current_folder, self._sort, self._sort_desc, self._min_rating)
            return
        text = self._search_text.strip()
        if text:
            self._search_ctrl.run_now(text, self._sort, self._sort_desc, self._min_rating)
        elif self._current_folder:
            self._lib_ctrl.reload_current_folder(self._sort, self._sort_desc, self._min_rating)
        elif self._current_tag or self._all_tags_view:
            self._lib_ctrl.on_tag_selected(
                self._current_tag, self._sort, self._sort_desc, self._all_tags_view, self._min_rating
            )
        else:
            self._lib_ctrl.load_overview(self._sort, self._sort_desc, self._min_rating)
