import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import (
    Q_ARG,
    QItemSelectionModel,
    QMetaObject,
    QModelIndex,
    QProcess,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
)

from app import imaging, theme
from app.app_state import AppState
from app.backup_service import BackupService
from app.catalog import Catalog
from app.config import as_int, settings
from app.coordinators_background import BackgroundCoordinatorMixin
from app.coordinators_keys import KeyShortcutsMixin
from app.coordinators_library import LibraryStateMixin
from app.coordinators_maintenance import (
    CleanupReportDialog as CleanupReportDialog,  # re-export для тестов/внешнего API
)
from app.coordinators_maintenance import (
    MaintenanceMixin,
)
from app.coordinators_maintenance import (
    _MenuJobThread as _MenuJobThread,
)
from app.coordinators_ml import MLCoordinatorMixin
from app.coordinators_ui import MainWindowUIMixin
from app.fsutil import move_to_recycle_bin, remove_empty_parents
from app.i18n import t
from app.models import ROW_PHOTO
from app.paths import _is_under
from app.ui.context_menus import ContextMenuFactory, _safe_exec, ensure_selection_on_right_click
from app.ui.task_queue import (
    TaskPriority as TaskPriority,  # re-export: импортируется тестами
)
from app.ui.task_queue import (
    _TaskQueuePanel as _TaskQueuePanel,
)
from app.version import APP_TITLE
from app.views.tags import TagManagerDialog, TagsDialog
from app.workers import Worker, thumb_dest_for

logger = logging.getLogger(__name__)

# сохраняем оригинальный exec для совместимости с monkeypatch в тестах
_ORIGINAL_QMENU_EXEC = QMenu.exec

AUTO_SCAN_DELAY_MS = 15000  # первый фоновый скан — когда окно устоялось
SEARCH_MAX_RESULTS = 5000  # сколько совпадений поиска отдаём в ленту за раз
AUTO_SCAN_INTERVAL_MS = 10 * 60 * 1000  # период фонового обновления базы


class MainWindow(
    BackgroundCoordinatorMixin, MaintenanceMixin, LibraryStateMixin,
    MainWindowUIMixin, KeyShortcutsMixin, MLCoordinatorMixin, QMainWindow,
):
    orphanThumbsRemoved = Signal(int)  # фоновая уборка кэша миниатюр: сколько удалено

    # --- состояние приложения (этап 2 рефакторинга) -------------------------
    # AppState — единственное хранилище этих значений. Имена атрибутов
    # сохранены как property-прокси: десятки тестов и слотов читают/пишут
    # их напрямую, и этот контракт не должен меняться.
    @property
    def _current_folder(self) -> str | None:
        # MainWindow использует None как «нет папки», AppState — пустую строку.
        return self.app_state.current_folder or None

    @_current_folder.setter
    def _current_folder(self, value: str | None):
        self.app_state.current_folder = value or ""

    @property
    def _current_tag(self) -> str:
        return self.app_state.current_tag

    @_current_tag.setter
    def _current_tag(self, value: str):
        self.app_state.current_tag = value or ""

    @property
    def _sort(self) -> str:
        return self.app_state.sort_key

    @_sort.setter
    def _sort(self, value: str):
        self.app_state.set_sort(value, self.app_state.sort_desc)

    @property
    def _sort_desc(self) -> bool:
        return self.app_state.sort_desc

    @_sort_desc.setter
    def _sort_desc(self, value: bool):
        self.app_state.set_sort(self.app_state.sort_key, bool(value))

    @property
    def _folder_sort(self) -> str:
        return self.app_state.folder_sort_key

    @_folder_sort.setter
    def _folder_sort(self, value: str):
        self.app_state.set_folder_sort(value, self.app_state.folder_sort_desc)

    @property
    def _folder_sort_desc(self) -> bool:
        return self.app_state.folder_sort_desc

    @_folder_sort_desc.setter
    def _folder_sort_desc(self, value: bool):
        self.app_state.set_folder_sort(self.app_state.folder_sort_key, bool(value))

    @property
    def _thumb_size_key(self) -> str:
        return self.app_state.thumb_size

    @_thumb_size_key.setter
    def _thumb_size_key(self, value: str):
        self.app_state.thumb_size = value

    @property
    def _search_text(self) -> str:
        return self.app_state.search_text

    @_search_text.setter
    def _search_text(self, value: str):
        self.app_state.search_text = value or ""

    def __init__(self, data_dir: Path):
        super().__init__()
        self.orphanThumbsRemoved.connect(self._on_orphan_thumbs_removed)
        self.setWindowTitle(APP_TITLE)
        self.resize(1280, 800)
        self.setMinimumSize(900, 600)
        self.data_dir = data_dir
        self.settings = settings()
        # Состояние создаётся сразу: property-прокси выше используются уже
        # в _build_menu/_restore_state, которые идут до _build_ui.
        self.app_state = AppState(self)
        try:
            from app.imaging import ALL_SUPPORTED_EXTS, DOCUMENT_EXTS, VIDEO_EXTS
            raw = self.settings.value("file_types/enabled", "")
            if raw:
                exts = [x.strip().lower() for x in str(raw).split(",") if x.strip()]
                # миграция: старые настройки не содержали видео/документы — добавить их
                # (только один раз, чтобы не затирать пользовательский выбор)
                migrated = str(self.settings.value("file_types/migrated_v2", "false")).lower() == "true"
                if not migrated:
                    if not (set(exts) & set(VIDEO_EXTS)):
                        exts = exts + sorted(VIDEO_EXTS)
                    if not (set(exts) & set(DOCUMENT_EXTS)):
                        exts = exts + sorted(DOCUMENT_EXTS)
                    self.settings.setValue("file_types/migrated_v2", "true")
                self.settings.setValue("file_types/enabled", ",".join(sorted(set(exts))))
                self.settings.sync()
                imaging.set_allowed_exts(exts)
            else:
                self.settings.setValue("file_types/enabled", ",".join(sorted(ALL_SUPPORTED_EXTS)))
                self.settings.sync()
                imaging.set_allowed_exts(list(ALL_SUPPORTED_EXTS))
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        # Библиотека остаётся в catalog.db, а тяжёлый кеш (хеши, семантика,
        # результаты поиска дубликатов) — в отдельном similarity.db рядом
        # с кэшем ORB-признаков.
        self.catalog = Catalog(
            data_dir / "catalog.db",
            similarity_path=data_dir / "similarity" / "similarity.db",
        )
        # старый кэш признаков лежал в корне данных — переносим один раз
        from app.features import relocate_feature_cache

        relocate_feature_cache(
            str(data_dir / "features"), self.catalog.features_dir
        )
        # сироты базы (папки вне корней, например Downloads из старой базы)
        # вычищаются разово при запуске — дерево их и так не показывает
        self.catalog.prune_outside_roots()
        self.thumbs_dir = str(data_dir / "thumbs")

        # Сервис бэкапа БД (T4.1)
        self._backup_service = BackupService(
            self.catalog,
            self,
            keep=as_int(self.settings.value("backups/keep_count", 10), 10),
        )
        self._backup_service.backupDone.connect(
            lambda p: self.statusBar().showMessage(f"Бэкап создан: {p}", 8000)
        )
        self._backup_service.backupFailed.connect(
            lambda m: self.statusBar().showMessage(f"Ошибка бэкапа: {m}", 8000)
        )
        self._backup_service.start()

        # периодическая проверка давления памяти (T1.8)
        self._mem_timer = QTimer(self)
        self._mem_timer.setInterval(30_000)
        self._mem_timer.timeout.connect(self._check_memory_pressure)
        self._mem_timer.start()

        # Фоновая проверка целостности БД при старте (не блокирует UI)
        def _integrity_bg():
            try:
                res = self.catalog.integrity_check()
                if res and res.lower() not in ("ok",):
                    logger.warning("DB integrity check: %s", res)
                    try:
                        QMetaObject.invokeMethod(
                            self, "_show_integrity_warning",
                            Qt.ConnectionType.QueuedConnection,
                            Q_ARG(str, res),
                        )
                    except Exception:
                        pass
            except Exception:
                logger.debug("integrity check failed", exc_info=True)

        import threading
        threading.Thread(target=_integrity_bg, daemon=True).start()

        self._thread = QThread(self)
        self._worker = Worker(
            self.thumbs_dir,
            str(data_dir / "catalog.db"),
            self.catalog.similarity_path,
        )
        self._worker.moveToThread(self._thread)
        self._worker.folderScanned.connect(self._on_folder_scanned)
        self._worker.foldersScanned.connect(self._on_root_folders_scanned)
        self._worker.photosScanned.connect(self._on_photos_scanned)
        self._worker.thumbReady.connect(self._on_thumb_ready)
        self._worker.thumbFailed.connect(self._on_thumb_failed)
        self._worker.scanCancelled.connect(self._on_scan_cancelled)
        self._worker.thumbCancelled.connect(self._on_thumb_cancelled)
        self._worker.progress.connect(self._on_worker_progress)
        self._thread.start(QThread.Priority.LowPriority)
        thread = self._thread
        self.destroyed.connect(
            lambda _obj=None, _thread=thread: (
                _thread.quit() if _thread.isRunning() else None,
                _thread.wait(2000),
            )
        )

        self.setStyleSheet(theme.build_qss())
        self._build_menu()
        self._build_ui()
        self._restore_state()
        self._install_key_shortcuts()
        self._install_ml_indexer()
        saved_theme = self.settings.value("theme", "dark")
        if saved_theme in ("dark", "light"):
            self._set_theme(saved_theme)
        QTimer.singleShot(100, self._startup_load)
        QTimer.singleShot(20_000, self._cleanup_orphan_thumbs_background)
        QTimer.singleShot(90_000, self._cleanup_features_background)
        if self.catalog.vacuum_pending:
            QTimer.singleShot(45_000, self._vacuum_after_migration)








    def closeEvent(self, event):
        self._closing = True
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.splitter.saveState())
        self.settings.setValue("current_folder", self._current_folder or "")
        # sync после всех setValue: иначе splitter/current_folder могли не
        # дойти до диска (sync стоял раньше них) и терялись при перезапуске
        self.settings.sync()
        # tree_mode сохраняет _set_tree_mode: из self.tree.mode нельзя —
        # в режиме «теги» дерево остаётся в прежнем режиме и затёрло бы выбор
        self._scan_ctrl.stop()
        self._stop_ml_index()
        self._backup_service.stop()
        self._backup_service.wait(10.0)
        # отменяем и дожидаемся фоновых загрузок библиотеки и экспорта,
        # иначе QThread уничтожается работающим и процесс падает на выходе
        self._lib_ctrl.stop()
        self._search_ctrl.stop()
        self.model.stop_fetching()
        try:
            self.photo_page.shutdown(5.0)
        except Exception:
            logger.debug("photo page shutdown failed", exc_info=True)
        # 8 с > PRAGMA busy_timeout=5000: поток, ожидавший SQLite-лок,
        # успеет выйти до уничтожения QWidget/интерпретатора
        if not self._lib_ctrl.loader.wait(8000):
            logger.error("загрузки библиотеки не завершились при закрытии")
        if not self._search_ctrl.loader.wait(8000):
            logger.error("загрузки поиска не завершились при закрытии")
        if not self._hash_svc.stop_and_wait(10.0):
            logger.error("hash thread still running at close — data may be written after exit")
        self._stop_worker()
        # QThread операции (скан/оптимизация/сброс кэша) не имеет родителя:
        # без ожидания он уничтожится работающим и уронит процесс
        self._wait_background_thread(
            getattr(self, "_op_thread", None), 10.0, "operation"
        )
        if self._dup_page is not None:
            self._dup_page.shutdown()
        # Раньше здесь был processEvents(): он доставлял отложенные сигналы
        # скана/таймеров ПОСЛЕ остановки сервисов и мог перезапустить
        # хеширование или новую загрузку во время закрытия (SIGABRT на выходе).
        # фоновые демоны (уборка сирот, чистка кэша признаков, VACUUM после
        # миграции) — дожидаемся их завершения, чтобы не ронять процесс и не
        # убивать VACUUM в середине записи; по таймауту оставляем демонами
        for thread in list(self._menu_jobs):
            if thread.isRunning():
                thread.wait(5000)
                if thread.isRunning():
                    logger.warning("menu job %s still running at close", thread.job_id)
        for thread in list(self._maintenance_threads):
            if thread is not None and thread.is_alive():
                thread.join(5.0)
                if t.is_alive():
                    logger.warning(
                        t('ui_9e9e8b475907', "фоновый поток %s не завершился за 5 с — оставляю демоном"),
                        t.name,
                    )
        super().closeEvent(event)









        # первый запуск хеширования — после показа окна (_startup_load)







    def _check_memory_pressure(self):
        try:
            if self.model.thumb_cache.check_memory_pressure(1500.0):
                self.statusBar().showMessage("Кэш миниатюр очищен (давление памяти)", 5000)
        except Exception:
            logger.debug("memory pressure check failed", exc_info=True)









    def _rebuild_tree(self):
        if self._closing:
            return
        folders = self._visible_folders()
        if folders:
            self.tree.rebuild(folders, self._folder_sort, self._folder_sort_desc)
            if self._current_folder:
                self.tree.select_path(self._current_folder)

    def _visible_folders(self) -> list[dict]:
        roots = self.catalog.list_roots()
        if not roots:
            return []
        root_paths = [r["path"] for r in roots]
        all_folders = self.catalog.get_folders()
        if getattr(self.tree, "mode", "tree") == "tag":
            tagged = self.catalog.tagged_folder_counts()
            if not tagged:
                return []
            keys = {self._folder_key(path): int(n or 0) for path, n in tagged.items()}
            for path in list(keys):
                parent = os.path.dirname(path)
                while parent and parent != path:
                    keys.setdefault(self._folder_key(parent), 0)
                    next_parent = os.path.dirname(parent)
                    if next_parent == parent:
                        break
                    parent = next_parent
            out = []
            for f in all_folders:
                key = self._folder_key(f["path"])
                if key in keys:
                    item = dict(f)
                    item["photo_count"] = keys[key]
                    out.append(item)
            return out
        if getattr(self.tree, "mode", "tree") == "rating":
            rated = self.catalog.rated_folder_counts()
            if not rated:
                return []
            keys = {self._folder_key(path): int(n or 0) for path, n in rated.items()}
            # оставляем предков, чтобы дерево сохраняло иерархию
            for path in list(keys):
                parent = os.path.dirname(path)
                while parent and parent != path:
                    keys.setdefault(self._folder_key(parent), 0)
                    next_parent = os.path.dirname(parent)
                    if next_parent == parent:  # дошли до корня (/ или C:\)
                        break
                    parent = next_parent
            out = []
            for f in all_folders:
                key = self._folder_key(f["path"])
                if key in keys:
                    item = dict(f)
                    item["photo_count"] = keys[key]
                    out.append(item)
            return out
        searching = bool((getattr(self, "_search_text", "") or "").strip())
        if not searching:
            return [
                f for f in all_folders
                if any(_is_under(f["path"], r) for r in root_paths)
            ]

        # Во время поиска в дереве остаются только папки из результатов
        # и их предки (иначе дерево теряет иерархию). Счётчик папки показывает
        # число совпадений, а дерево само суммирует его по поддереву.
        counts = getattr(self, "_search_match_counts", None) or {}
        matches = getattr(self, "_search_folders", None) or set()
        keys: dict[str, int] = {}
        for path in matches:
            keys[self._folder_key(path)] = 0
        for path, n in counts.items():
            keys[self._folder_key(path)] = int(n or 0)
        visible = []
        for f in all_folders:
            p = f["path"]
            if not any(_is_under(p, r) for r in root_paths):
                continue
            key = self._folder_key(p)
            if key in keys:
                item = dict(f)
                item["photo_count"] = keys[key]
                visible.append(item)
            elif any(m.startswith(key + os.sep) for m in keys):
                item = dict(f)
                item["photo_count"] = 0
                visible.append(item)
        return visible

    @staticmethod
    def _folder_key(path: str) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    def _refresh_tree_counts(self):
        folders = self._visible_folders()
        if folders:
            self.tree.rebuild(folders, self._folder_sort, self._folder_sort_desc)
            if self._current_folder:
                self.tree.select_path(self._current_folder)






    def _on_model_about_to_reset(self):
        self._selected_paths.clear()

    def _on_model_reset_restore(self):
        self._update_stats_label()


    def _apply_folder_view(self, path, first_page, total, sections, pager):
        """Применить результат фоновой загрузки папки (первая страница)."""
        if path != self._current_folder:
            return  # ответ устаревшего запроса
        self.model.setVirtualSource(pager, total, async_fetch=True)
        self.model.setSections(sections or {})
        self._update_stats_label()
        # T5.2: приоритет хеширования — фото открытой папки
        try:
            self._hash_svc.set_priority_paths(
                [p["path"] for p in first_page if isinstance(p, dict)]
            )
        except Exception:
            logger.debug("set_priority_paths failed", exc_info=True)
        self._request_visible_thumbs()

    def _apply_overview(self, photos, sections):
        if self._current_folder or self._current_tag or self._search_text.strip():
            return  # пользователь уже ушёл из обзора
        self.model.setPhotos(photos)
        self.model.setSections(sections or {})
        self._update_stats_label()

    def _apply_tag_view(self, title, photos):
        if self._current_folder or not (self._current_tag or self._all_tags_view):
            return
        self.model.setPhotos(photos)
        self.model.setSections({})
        self._panel_title.setText(title)
        self._update_stats_label()


    def _tags_for_selected(self):
        """Пункт меню/контекстного меню: теги для выделенных фото."""
        paths = self._selected_photo_paths()
        if not paths:
            self.statusBar().showMessage(
                "Выделите фото, чтобы назначить теги", 5000
            )
            return
        self._open_tags_dialog(paths)

    def _open_folder_dialog(self):
        d = QFileDialog.getExistingDirectory(self, "Открыть папку", str(Path.home()))
        if d:
            self._add_root(d)

    def _add_root(self, path: str):
        self.catalog.add_root(path)
        self._rebuild_tree()
        self.tree.select_path(path)
        # запустить скан сразу
        self._scan_root(path, full=False)












    def _on_thumb_requested(self, path: str, existing: str = "", size: int = 0):
        size = size or self._thumb_size_px
        photo = self.catalog.get_photo(path) or {}
        mtime = photo.get("mtime") or 0
        if not mtime:
            try:
                mtime = int(os.stat(path).st_mtime)
            except OSError:
                mtime = 0
        dest = thumb_dest_for(self.thumbs_dir, path, mtime, size)
        # готовый кэш нужного размера — показать сразу
        if existing == dest and os.path.exists(dest):
            pm = QPixmap(dest)
            if not pm.isNull():
                self.model.setThumb(path, dest, 0, 0, "")
                return
        # кэш крупнее запрошенного — уменьшать из оригинала не нужно
        if existing and existing != dest and os.path.exists(existing):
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
        _size: int = 0,
    ):
        try:
            self.catalog.update_photo_meta(
                path,
                width or None,
                height or None,
                exif_dt or None,
                thumb_path,
            )
        except Exception:
            # БД может быть занята/недоступна — превью всё равно показываем,
            # следующий скан допишет метаданные.
            logger.debug("catalog meta update failed for %s", path, exc_info=True)
        # Update model's thumb cache
        self.model.setThumb(path, thumb_path, width, height, exif_dt)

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

    def _open_photo(self, row: int):
        self._task_queue._viewer_active = True
        self._task_queue.hide()
        self.pages.setCurrentWidget(self.photo_page)
        self.photo_page.open(row)

    def _back_to_library(self):
        # Photos viewed in the carousel must not stay selected in the grid
        self.grid.clearSelection()
        self.grid.setCurrentIndex(QModelIndex())
        self._task_queue._viewer_active = False
        if self._task_queue._tasks:
            self._task_queue.show()
            # Панель была скрыта в просмотрщике: без пересчёта она сохраняет
            # старую (например, свёрнутую) ширину и заголовок обрезается.
            self._position_task_queue()
        self.pages.setCurrentWidget(self.pages.widget(0))

    def _on_photo_index_changed(self, idx: int):
        # Move the current item without selecting it: selection is reserved
        # for explicit user actions in the grid and survives the carousel.
        model = self.grid.model()
        if model:
            index = model.index(idx, 0)
            if index.isValid():
                self.grid.selectionModel().setCurrentIndex(
                    index,
                    QItemSelectionModel.SelectionFlag.NoUpdate,
                )

    def _on_photo_edited(self, path: str):
        """Файл перезаписан редактором: обновить модель, БД и пересоздать превью."""
        try:
            st = os.stat(path)
            size, mtime = int(st.st_size), int(st.st_mtime)
        except OSError:
            logger.debug("edited file vanished: %s", path, exc_info=True)
            return
        # экспорт создаёт НОВЫЙ файл: без строки в каталоге он не появится
        # в сетке и не будет найден поиском
        try:
            self.catalog.upsert_photos([{
                "path": path,
                "folder": os.path.dirname(path),
                "name": os.path.basename(path),
                "size": size,
                "mtime": mtime,
            }])
        except Exception:
            logger.warning("could not add edited file to catalog: %s", path, exc_info=True)
        old_thumb = self.model.invalidatePhoto(path, size, mtime)
        if old_thumb:
            try:
                os.remove(old_thumb)
            except OSError:
                logger.debug("could not remove old thumb %s", old_thumb, exc_info=True)
        try:
            self.catalog.update_photo_stat(path, size, mtime)
        except Exception:
            logger.debug("catalog stat update failed for %s", path, exc_info=True)
        self._update_stats_label()
        if self._current_folder and not self._search_text.strip():
            self._lib_ctrl.reload_current_folder(self._sort, self._sort_desc)

    def _open_folder_in_explorer(self, path: str):
        path = os.path.normpath(path)
        is_file = os.path.isfile(path)
        if sys.platform == "win32":
            prog = "explorer.exe"
            args = ["/select,", path] if is_file else [path]
        elif sys.platform == "darwin":
            prog = "open"
            args = ["-R", path] if is_file else [path]
        else:
            prog = "xdg-open"
            args = [os.path.dirname(path) if is_file else path]
        try:
            QProcess.startDetached(prog, args)
        except Exception:
            logger.debug("could not open %s in explorer", path, exc_info=True)

    def _delete_selected(self):
        self._delete_paths(self._selected_photo_paths())

    def _delete_paths(self, paths: list[str]):
        if not paths:
            return
        reply = QMessageBox.question(
            self, t('ui_86ea33aef5e9', "Удалить"),
            f"Удалить {len(paths)} файл(ов) в корзину?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        succeeded, failed = move_to_recycle_bin(paths)
        for p in succeeded:
            try:
                old_thumb = self.catalog.remove_photo(p)
            except Exception:
                logger.debug("remove_photo failed for %s", p, exc_info=True)
                old_thumb = None
            if old_thumb:
                try:
                    os.remove(old_thumb)
                except OSError:
                    logger.debug("could not remove thumb %s", old_thumb, exc_info=True)
        if succeeded:
            self.catalog.delete_embeddings(succeeded)
            self.statusBar().showMessage(f"В Корзину: {len(succeeded)}", 6000)
        if failed:
            self.statusBar().showMessage(
                f"В Корзину: {len(succeeded)}, не удалось: {len(failed)}", 6000
            )
        # обновить текущее представление и дерево
        try:
            self._refresh_tree_counts()
        except Exception:
            logger.debug("tree refresh after delete failed", exc_info=True)
        if self._current_folder:
            self._reload_current_folder()
        elif self._search_text.strip():
            self._on_search(self._search_text)
        elif self._current_tag or self._all_tags_view:
            self._on_tag_selected(self._current_tag)
        else:
            self._load_overview()

    def _on_grid_context_menu(self, pos):
        # Ensure selection on right-click
        ensure_selection_on_right_click(
            self.grid,
            pos,
            self.grid.indexAt,
            self.grid.selectionModel(),
        )
        
        index = self.grid.indexAt(pos)
        if not index.isValid() or index.data(self.model.RowKindRole) != ROW_PHOTO:
            return

        path = self.model.data(index, self.model.PathRole)
        selected = self._selected_photo_paths() or ([path] if path else [])

        menu = ContextMenuFactory.create_photo_grid_menu(
            self,
            on_open_folder=lambda: self._open_folder_in_explorer(
                os.path.dirname(path)
            ) if path else None,
            on_tags=lambda: self._open_tags_dialog(selected),
            on_delete=self._delete_selected,
            on_rename=lambda: self._rename_photo(path),
            file_path=path,
            on_move=self._move_selected_to_folder,
            on_rating=self._rate_selected,
        )
        _safe_exec(menu, self.grid.mapToGlobal(pos))

    def _selected_photo_paths(self) -> list[str]:
        """Пути выделенных фото (без заголовков/разделителей), в порядке сетки."""
        out: list[str] = []
        seen: set[str] = set()
        for idx in self.grid.selectedIndexes():
            if idx.column() != 0:
                continue
            if idx.data(self.model.RowKindRole) != ROW_PHOTO:
                continue
            p = idx.data(self.model.PathRole)
            if p and p not in seen:
                seen.add(p)
                out.append(p)
        return out

    def _move_selected_to_folder(self):
        """Move selected photos to a target folder."""
        selected = self.grid.selectedIndexes()
        if not selected:
            return
        
        paths = []
        for idx in selected:
            if idx.column() == 0:
                path = self.model.data(idx, self.model.PathRole)
                if path:
                    paths.append(path)
        
        if not paths:
            return
        
        target = QFileDialog.getExistingDirectory(self, "Выберите папку назначения")
        if not target:
            return
        
        moves = []
        failed = 0
        for src in paths:
            src_p = Path(src)
            if not src_p.exists() or not src_p.is_file():
                continue
            if os.path.normpath(str(src_p.parent)) == os.path.normpath(target):
                continue
            dest = Path(target) / src_p.name
            if dest.exists():
                stem, suffix = src_p.stem, src_p.suffix
                n = 2
                while dest.exists():
                    dest = Path(target) / f"{stem} ({n}){suffix}"
                    n += 1
            try:
                shutil.move(str(src_p), str(dest))
                moves.append((str(src_p), str(dest)))
            except OSError:
                failed += 1
        
        if failed:
            QMessageBox.warning(self, t('ui_3c79fb960320', "Перемещение"), f"Не удалось переместить: {failed}")
        
        if not moves:
            return
        
        if not self._commit_file_moves(moves):
            self._refresh_current_view()
            return
        self._rebuild_tree()
        self._refresh_current_view()

    def _commit_file_moves(self, moves: list[tuple[str, str]]) -> bool:
        """Переписать перемещения в каталог; при сбое вернуть файлы на место.

        Файлы уже физически перемещены ``shutil.move``. Если запись в БД
        не удалась, оставлять файлы по новым путям нельзя: каталог продолжает
        ссылаться на старые пути, и photos расходятся с диском.
        """
        try:
            for _old, thumb in self.catalog.move_photos(moves):
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
            return True
        except Exception:
            logger.warning(
                "move_photos failed for %d moves — rollback files", len(moves), exc_info=True
            )
            restored = 0
            for src, dest in moves:
                try:
                    if os.path.exists(dest) and not os.path.exists(src):
                        shutil.move(dest, src)
                        restored += 1
                except OSError:
                    logger.warning("could not roll back %s -> %s", dest, src, exc_info=True)
            QMessageBox.warning(
                self,
                t('ui_3c79fb960320', "Перемещение"),
                f"Не удалось обновить каталог. Файлы возвращены: {restored} из {len(moves)}. "
                "Повторите операцию.",
            )
            return False




    def _apply_search_results(self, text, photos, sections):
        if not self._search_text.strip() or text != self._search_text.strip():
            return  # ответ устаревшего поиска
        self._search_folders = self._search_ctrl.search_folders
        self._search_match_counts = self._search_ctrl.search_match_counts
        self.model.setPhotos(photos)
        self.model.setSections(sections or {})
        # дерево папок должно показывать только папки из этого результата
        self._rebuild_tree()
        self._update_stats_label()
        if len(photos) >= SEARCH_MAX_RESULTS:
            self.statusBar().showMessage(
                f"Показаны первые {SEARCH_MAX_RESULTS} результатов (всего больше)", 8000
            )














    def _open_settings(self):
        """Настройки вынесены в app/ui/settings_dialog.py (этап 1 рефакторинга)."""
        from app.ui.settings_dialog import open_settings

        return open_settings(self)






    def _run_with_progress(self, operation: str, param=None, title: str = ""):
        """Запустить операцию в фоне и показывать её в очереди задач.

        Раньше здесь был WindowModal QProgressDialog: поток был фоновым, но
        всё окно блокировалось, и нельзя было продолжить работу с библиотекой.
        Теперь прогресс, отмена и статус идут через общую панель задач.
        """
        from PySide6.QtCore import QThread

        if operation == "regen_video" and not self._confirm_regen_video_previews():
            return
        running = getattr(self, "_op_thread", None)
        if running is not None and running.isRunning():
            self.statusBar().showMessage("Другая операция уже выполняется", 5000)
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
                        roots = self.win.catalog.list_roots()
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
                            self.progress.emit(i + 1, total_roots, f"Готово: {root_path}")
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                    elif self.op == "optimize":
                        if not self.win.catalog.optimize(
                            cancel=self.is_cancelled, on_stage=self.stage.emit
                        ):
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Оптимизация завершена")
                    elif self.op == "reset_duplicates":
                        if not self.win.catalog.clear_duplicate_cache(cancel=self.is_cancelled):
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Кэш очищен")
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
                        self.progress.emit(1, 1, "Готово")
                    elif self.op == "regen_video":
                        # работа идёт здесь же, в этом потоке: раньше метод
                        # запускал ещё один поток и крутил вечный while
                        total = len(self.win.catalog.video_photo_paths())
                        self.done_total = self.win._regen_video_previews(
                            lambda done, total=total: self.progress.emit(
                                done, total, f"Обработано: {done} из {total}"
                            ),
                            cancel=self.is_cancelled,
                        )
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Готово")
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

        t = _OpThread(self, operation, param)
        # держим ссылку: без неё Python соберёт QThread, пока он ещё работает
        self._op_thread = t
        t.scanRootRequested.connect(self._scan_root)
        t.finished.connect(
            lambda t=t: setattr(self, "_op_thread", None)
            if getattr(self, "_op_thread", None) is t
            else None
        )
        t.progress.connect(
            lambda done, total, msg: self._task_queue.update_task(task_key, done, total, msg)
        )

        def _finish_task(state: str, message: str):
            self._task_queue.set_status(task_key, state)
            self._task_queue.remove_task(task_key)
            self.statusBar().showMessage(message, 8000)

        # Пересборку FTS прерывать нельзя: убираем кнопку отмены в строке очереди
        t.stage.connect(
            lambda s: self._task_queue.add_task(task_key, title, cancellable=False)
            if s == "fts"
            else None
        )
        t.finished_ok.connect(lambda: _finish_task("completed", f"{title}: готово"))
        t.finished_cancelled.connect(lambda: _finish_task("cancelled", f"{title}: отменено"))
        if operation == "regen_video":
            # этот слот подключается последним: его итог важнее общего «готово»
            t.finished_ok.connect(lambda t=t: self._after_regen_video_previews(t.done_total))
            t.finished_cancelled.connect(
                lambda t=t: self._after_regen_video_previews(t.done_total, cancelled=True)
            )
        if operation == "cleanup_empty":
            # даже при отмене уже удалённые папки нужно убрать из каталога
            def _apply_cleanup(cancelled: bool = False):
                result = getattr(t, "result", None)
                if result:
                    self._on_cleanup_finished(result[0], result[1], show_report=not cancelled)

            t.finished_ok.connect(lambda: _apply_cleanup(False))
            t.finished_cancelled.connect(lambda: _apply_cleanup(True))

        def _on_operation_error(message: str):
            _finish_task("failed", f"{title}: ошибка")
            QMessageBox.critical(self, t('ui_72aecd9ad856', "Ошибка"), message)

        t.finished_err.connect(_on_operation_error)
        t.start()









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
        if self.pages.currentWidget() is not self._dup_page:
            self._page_before_dup = self.pages.currentWidget()
        self.pages.setCurrentWidget(self._dup_page)
        self._show_duplicates_queue()

    def _close_duplicates(self):
        if self._dup_page is not None:
            self._dup_page._stop_search()
            from PySide6.QtCore import QCoreApplication
            QCoreApplication.processEvents()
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
        self.catalog.delete_embeddings(paths)
        for p in paths:
            self.catalog.remove_photo(p)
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
        self._rebuild_tree()
        msg = f"В Корзину: {len(paths)}"
        if removed:
            msg += f", удалено пустых папок: {len(removed)}"
        if paths or removed:
            self.statusBar().showMessage(msg, 8000)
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

    def _tags_or_tag_manager(self):
        if self._current_tag:
            # Диалог тегов принимает список ПУТЕЙ фото. Раньше сюда
            # передавалось имя тега (строка), и TagsDialog разбивал её
            # на отдельные символы — в диалоге было «фото» по числу букв,
            # а по OK теги писались на мусорные пути.
            self._open_tags_dialog(self._selected_photo_paths() or self.model.paths())
        else:
            # иначе — менеджер тегов
            dlg = TagManagerDialog(self.catalog, self)
            dlg.exec()

    def _open_tags_dialog(self, paths):
        """Диалог тегов для одного или нескольких фото."""
        if isinstance(paths, str):
            paths = [paths]
        paths = [p for p in (paths or []) if p]
        if not paths:
            return
        dlg = TagsDialog(self.catalog, paths, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            self._refresh_tags()

    def _refresh_tags(self):
        """Перечитать список тегов (после назначения/удаления/скана)."""
        self.tag_panel.refresh()
        if getattr(self.tree, "mode", "tree") == "tag":
            self._rebuild_tree()
            self._lib_ctrl.load_tagged(None, self._sort, self._sort_desc)

    def _open_folder_manager(self):
        from app.views.folder_manager import FolderManagerDialog
        dlg = FolderManagerDialog(self.catalog, self)
        dlg.exec()
        self._rebuild_tree()

    def _show_about(self):
        from app.version import about_text

        QMessageBox.about(self, t('ui_dfaa3a808f88', "О PhotoDesk"), about_text())









    def _on_files_dropped(self, paths: list[str], target: str | None = None):
        """Drop на дерево: папки добавляются корнями, файлы переносятся в папку.

        ``target`` — папка, на которую бросили файлы; после переноса опустевшие
        папки-источники и их пустые предки удаляются, каталог синхронизируется.
        """
        # Папки добавляются корнями НЕЗАВИСИМО от цели drop. Раньше это
        # работало только когда дерево пусто: _folder_at() подменял пустую
        # цель на currentItem(), и каталоги молча игнорировались.
        for p in paths:
            if os.path.isdir(p):
                self._add_root(p)
        files = [p for p in paths if not os.path.isdir(p)]
        if not files:
            return
        if target is None:
            return
        paths = files

        target = os.path.normpath(target)
        if not os.path.isdir(target):
            return
        moves: list[tuple[str, str]] = []
        sources: set[str] = set()
        failed = 0
        for src in paths:
            sp = Path(src)
            if not sp.is_file():
                continue
            if os.path.normpath(str(sp.parent)) == target:
                continue
            dest = Path(target) / sp.name
            if dest.exists():
                stem, suffix = sp.stem, sp.suffix
                n = 2
                while dest.exists():
                    dest = Path(target) / f"{stem} ({n}){suffix}"
                    n += 1
            try:
                shutil.move(str(sp), str(dest))
            except OSError:
                failed += 1
                continue
            moves.append((str(sp), str(dest)))
            sources.add(os.path.normpath(str(sp.parent)))

        if failed:
            QMessageBox.warning(self, t('ui_3c79fb960320', "Перемещение"), f"Не удалось переместить: {failed}")
        if not moves:
            return

        if not self._commit_file_moves(moves):
            self._rebuild_tree()
            return

        # опустевшие папки-источники + пустые предки (в пределах корней)
        roots = [r["path"] for r in self.catalog.list_roots()]
        removed, _failed_dirs = remove_empty_parents(sorted(sources), roots)
        if removed:
            try:
                self.catalog.drop_folders(removed)
            except Exception:
                logger.debug("drop_folders failed after drop-move", exc_info=True)
            if self._current_folder and not os.path.isdir(self._current_folder):
                self._current_folder = None
        self._rebuild_tree()

        status = f"Перемещено в «{os.path.basename(target) or target}»: {len(moves)}"
        if removed:
            status += f", удалено пустых папок: {len(removed)}"
        self.statusBar().showMessage(status, 8000)

        if self._current_folder:
            self._reload_current_folder()
        else:
            self._load_overview()

    def _on_folder_context_menu(self, pos, path: str):
        """Show context menu for folder in tree."""
        menu = ContextMenuFactory.create_folder_tree_menu(
            self,
            path,
            on_scan=lambda: self._scan_root(path, full=True),
            on_remove=lambda: self._remove_root(path),
            on_rename=lambda: self._rename_folder(path),
            on_delete=lambda: self._delete_folder(path),
        )
        _safe_exec(menu, pos)

    def _rename_photo(self, path: str):
        """Переименовать фото: файл + запись каталога, с откатом при ошибке БД."""
        if not path or not os.path.isfile(path):
            return
        from PySide6.QtWidgets import QInputDialog

        old = os.path.abspath(path)
        name, ok = QInputDialog.getText(
            self, "Переименовать фото", "Новое имя файла:", text=os.path.basename(old)
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        if os.sep in name or (os.altsep and os.altsep in name):
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_fcd5df926f0e', "Имя не должно содержать разделитель пути."))
            return
        new = os.path.join(os.path.dirname(old), name)
        if new == old:
            return
        if os.path.exists(new):
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_14ad64f6837a', "Файл с таким именем уже существует."))
            return
        try:
            os.rename(old, new)
        except OSError as exc:
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось переименовать файл: {exc}")
            return
        try:
            self.catalog.move_photos([(old, new)])
        except Exception as exc:
            try:
                os.rename(new, old)  # вернуть файл на место
            except OSError:
                logger.warning("rename rollback failed: %s", new, exc_info=True)
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось обновить каталог: {exc}")
            return
        st = os.stat(new)
        self.catalog.upsert_photos([{
            "path": new,
            "folder": os.path.dirname(new),
            "name": name,
            "size": int(st.st_size),
            "mtime": int(st.st_mtime),
        }])
        self._refresh_current_view()
        self.statusBar().showMessage(f"Переименовано: {name}", 5000)

    def _rename_folder(self, path: str):
        """Переименовать папку: диск + все пути в каталоге."""
        if not path or not os.path.isdir(path):
            return
        from PySide6.QtWidgets import QInputDialog

        old = os.path.abspath(path)
        name, ok = QInputDialog.getText(
            self, "Переименовать папку", "Новое имя папки:", text=os.path.basename(old)
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        if os.sep in name or (os.altsep and os.altsep in name):
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_fcd5df926f0e', "Имя не должно содержать разделитель пути."))
            return
        new = os.path.join(os.path.dirname(old), name)
        if new == old:
            return
        if os.path.exists(new):
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_ff371fe74dc1', "Папка с таким именем уже существует."))
            return
        try:
            os.rename(old, new)
        except OSError as exc:
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось переименовать папку: {exc}")
            return
        try:
            self.catalog.rename_folder(old, new)
        except Exception as exc:
            try:
                os.rename(new, old)
            except OSError:
                logger.warning("folder rename rollback failed: %s", new, exc_info=True)
            QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось обновить каталог: {exc}")
            return
        if self._current_folder and _is_under(self._current_folder, old):
            self._current_folder = new + self._current_folder[len(old):]
        self._rebuild_tree()
        self._refresh_current_view()
        self.statusBar().showMessage(f"Папка переименована: {name}", 5000)

    def _delete_folder(self, path: str):
        """Удалить папку с содержимым в корзину и убрать её из каталога."""
        if not path or not os.path.isdir(path):
            return
        reply = QMessageBox.question(
            self, t('ui_c818ab41720f', "Удалить папку"),
            f"Удалить папку «{os.path.basename(path)}» и её содержимое в Корзину?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        from app.fsutil import move_to_recycle_bin

        succeeded, failed = move_to_recycle_bin([path])
        if not succeeded:
            QMessageBox.warning(self, t('ui_86ea33aef5e9', "Удалить"), t('ui_e0efe59b9d07', "Не удалось удалить папку."))
            return
        self.catalog.delete_root_content(path)
        self.catalog.remove_root(path)
        if self._current_folder and _is_under(self._current_folder, path):
            self._current_folder = None
        self._rebuild_tree()
        if self._current_folder:
            self._reload_current_folder()
        else:
            self._load_overview()
        msg = f"Удалено в Корзину: {os.path.basename(path)}"
        if failed:
            msg += f" (не удалось: {len(failed)})"
        self.statusBar().showMessage(msg, 8000)

    def _remove_root(self, path: str):
        """Remove a root folder from tracking."""
        reply = QMessageBox.question(
            self, t('ui_c818ab41720f', "Удалить папку"),
            f"Удалить папку '{os.path.basename(path)}' из отслеживаемых?\nФайлы на диске не будут затронуты.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.catalog.remove_root(path)
            self._rebuild_tree()