import logging
import os
import shutil
import sys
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
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
)

from app import imaging, theme
from app.app_state import AppState
from app.backup_service import BackupService
from app.catalog import Catalog
from app.config import as_bool, as_int, settings
from app.coordinators_background import BackgroundCoordinatorMixin
from app.coordinators_duplicates import DuplicatesCoordinatorMixin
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
from app.coordinators_tasks import TaskRunnerMixin
from app.coordinators_ui import MainWindowUIMixin
from app.fsutil import move_to_recycle_bin, remove_empty_parents
from app.i18n import t
from app.main_window_folder_ops import MainWindowFolderOpsMixin
from app.main_window_thumbs import MainWindowThumbMixin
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
from app.views.properties import PropertiesDialog
from app.views.tags import TagManagerDialog, TagsDialog
from app.workers import Worker

logger = logging.getLogger(__name__)

# сохраняем оригинальный exec для совместимости с monkeypatch в тестах
_ORIGINAL_QMENU_EXEC = QMenu.exec

AUTO_SCAN_DELAY_MS = 15000  # первый фоновый скан — когда окно устоялось
SEARCH_MAX_RESULTS = 5000  # сколько совпадений поиска отдаём в ленту за раз
AUTO_SCAN_INTERVAL_MS = 10 * 60 * 1000  # период фонового обновления базы


class MainWindow(
    BackgroundCoordinatorMixin, MaintenanceMixin, LibraryStateMixin,
    MainWindowUIMixin, KeyShortcutsMixin, MLCoordinatorMixin, MainWindowThumbMixin,
    MainWindowFolderOpsMixin, TaskRunnerMixin, DuplicatesCoordinatorMixin, QMainWindow,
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
            from app.imaging import ALL_SUPPORTED_EXTS, VIDEO_EXTS
            raw = self.settings.value("file_types/enabled", "")
            if raw:
                exts = [x.strip().lower() for x in str(raw).split(",") if x.strip()]
                supported = set(ALL_SUPPORTED_EXTS)
                had_media = bool(set(exts) & supported)
                # миграция: старые настройки не содержали видео — добавить их
                # (только один раз, чтобы не затирать пользовательский выбор)
                migrated = str(self.settings.value("file_types/migrated_v2", "false")).lower() == "true"
                if not migrated:
                    if not (set(exts) & set(VIDEO_EXTS)):
                        exts = exts + sorted(VIDEO_EXTS)
                    self.settings.setValue("file_types/migrated_v2", "true")
                # Документы больше не поддерживаются: вычищаем их (и любые
                # неизвестные расширения) из старого выбора.
                exts = sorted(set(exts) & supported)
                if not exts or not had_media:
                    # в старой настройке были только документы — показываем все фото/видео
                    exts = sorted(ALL_SUPPORTED_EXTS)
                self.settings.setValue("file_types/enabled", ",".join(exts))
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
            lambda p: self.statusBar().showMessage(t("backup_created_fmt", "Бэкап создан: {path}").format(path=p), 8000)
        )
        self._backup_service.backupFailed.connect(
            lambda m: self.statusBar().showMessage(t("backup_error_fmt", "Ошибка бэкапа: {error}").format(error=m), 8000)
        )
        # Автобэкап по умолчанию выключен (настройка backups/enabled=False).
        if as_bool(self.settings.value("backups/enabled", False), False):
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
        self._worker.scanChanges.connect(self._on_scan_changes)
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
        QTimer.singleShot(1_000, self._populate_search_index_background)
        self._auto_opt_timer = QTimer(self)
        self._auto_opt_timer.setInterval(6 * 3600 * 1000)
        self._auto_opt_timer.timeout.connect(self._maybe_auto_optimize)
        self._auto_opt_timer.start()
        # Периодически сливать/обрезать WAL: после долгих сканов и ML-индексации
        # он иначе разрастается до гигабайтов (см. journal_size_limit в Catalog).
        self._wal_timer = QTimer(self)
        self._wal_timer.setInterval(30 * 60 * 1000)
        self._wal_timer.timeout.connect(self._wal_checkpoint_background)
        self._wal_timer.start()
        QTimer.singleShot(30_000, self._maybe_auto_optimize)
        QTimer.singleShot(20_000, self._cleanup_orphan_thumbs_background)
        QTimer.singleShot(90_000, self._cleanup_features_background)
        if self.catalog.vacuum_pending:
            QTimer.singleShot(45_000, self._vacuum_after_migration)








    def _tray_icon(self):
        """Пиктограмма приложения для трея (совпадает с иконкой окна)."""
        icon = self.windowIcon()
        if icon.isNull():
            from main import make_app_icon
            icon = make_app_icon()
            self.setWindowIcon(icon)
        return icon

    def _ensure_tray(self):
        from app.tray import PhotoDeskTray, tray_available

        if getattr(self, "_tray", None) is not None:
            return self._tray
        if not tray_available():
            return None
        self._tray = PhotoDeskTray(self, self._tray_icon(), self)
        self._tray.show()
        return self._tray

    def _quit_app(self):
        """Принудительный выход (Файл → Выход / трей → Выйти), минуя трей."""
        # Флаг до close(): closeEvent не должен предлагать «Свернуть в трей»
        # и не должен прятать окно при явном выходе.
        self._closing = True
        tray = getattr(self, "_tray", None)
        if tray is not None:
            tray.hide()
            tray.setParent(None)
            self._tray = None
        self.close()

    def _minimize_to_tray(self) -> bool:
        tray = self._ensure_tray()
        if tray is None:
            return False
        self.hide()
        tray.showMessage(
            t('tray_tooltip', "PhotoDesk"),
            t('close_tray_message', "PhotoDesk свёрнут в трей."),
            tray.icon(),
            2500,
        )
        return True

    def closeEvent(self, event):
        # «Крестик» окна: в first close предлагаем выбор или сразу сворачиваем
        # в трей according to настройке. Программный close() в среде без трея
        # (тесты/оффскрин) работает как обычный выход.
        if not self._closing:
            from app.tray import ask_close_action, tray_available

            action = str(self.settings.value("ui/close_action", "ask"))
            if tray_available() and action in ("ask", "tray"):
                if action == "ask" and not bool(getattr(self, "_close_choice_made", False)):
                    choice = ask_close_action(self)
                    if choice is None:
                        event.ignore()
                        return
                    action = choice
                    self._close_choice_made = True
                    self.settings.setValue("ui/close_action", action)
                    self.settings.sync()
                if action == "tray" and self._minimize_to_tray():
                    event.ignore()
                    return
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
                if thread.is_alive():
                    logger.warning(
                        t('ui_9e9e8b475907', "фоновый поток %s не завершился за 5 с — оставляю демоном"),
                        getattr(thread, "name", "?"),
                    )
        try:
            self.catalog.optimize_stats()
        except Exception:
            logger.debug("PRAGMA optimize on close failed", exc_info=True)
        super().closeEvent(event)









        # первый запуск хеширования — после показа окна (_startup_load)







    def _check_memory_pressure(self):
        try:
            if self.model.thumb_cache.check_memory_pressure(1500.0):
                self.statusBar().showMessage(t("cache_cleared_pressure", "Кэш миниатюр очищен (давление памяти)"), 5000)
        except Exception:
            logger.debug("memory pressure check failed", exc_info=True)









    def _retranslate_ui(self):
        """Пересоздать части UI с фиксированными строками после смены языка."""
        # QMenuBar.clear() делает build_main_menu идемпотентным.
        self._build_menu()
        tray = getattr(self, "_tray", None)
        if tray is not None:
            tray.refresh_language()
        self.setWindowTitle(APP_TITLE)
        if hasattr(self, "search"):
            self.search.setPlaceholderText(t('ui_9fbeb9103feb', "Поиск по имени файла или папке…"))
        if hasattr(self, "rating_filter"):
            self._populate_rating_filter()
        hint = self.findChild(QLabel, "emptyHint")
        if hint is not None:
            hint.setText(t('ui_ecb7c6a5595c', "Откройте папку (Файл → Открыть папку…)\nили перетащите её в окно"))
        if hasattr(self, "_update_stats_label"):
            self._update_stats_label()
        if hasattr(self, "_update_scan_indicator"):
            self._update_scan_indicator()
        if getattr(self, "_last_scan_done", ""):
            self.statusBar().showMessage(
                t('scan_finished', "Сканирование завершено: {}").format(self._last_scan_done),
                5000,
            )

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

    def _invalidate_search_cache(self):
        """Сбросить кэш результатов поиска после изменения каталога."""
        ctrl = getattr(self, "_search_ctrl", None)
        clear = getattr(ctrl, "invalidate_cache", None)
        if callable(clear):
            clear()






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
        if (self._current_folder or self._current_tag or self._all_tags_view
                or self._search_text.strip()):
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
                t("select_photos_for_tags", "Выделите фото, чтобы назначить теги"), 5000
            )
            return
        self._open_tags_dialog(paths)

    def _open_folder_dialog(self):
        d = QFileDialog.getExistingDirectory(self, t("open_folder_title", "Открыть папку"), str(Path.home()))
        if d:
            self._add_root(d)

    def _add_root(self, path: str):
        self.catalog.add_root(path)
        self._rebuild_tree()
        self.tree.select_path(path)
        # запустить скан сразу
        self._scan_root(path, full=False)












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
        if getattr(self, "_library_refresh_pending", False):
            self._library_refresh_pending = False
            self._refresh_tree_counts()
            self._refresh_current_view()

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
        self._invalidate_search_cache()
        self._update_stats_label()
        # Экспортированный файл уже добавлен в каталог, поэтому скан не сочтёт
        # его новым — хеши и ML-вектор нужно запросить явно.
        request = getattr(self, "_request_new_photo_processing", None)
        if callable(request):
            request()
        # В просмотрщике не перезагружаем модель под открытым фото: reset
        # вернул бы оригинал вместо показанного результата экспорта.
        # Лента обновится при возврате в библиотеку.
        if getattr(self, "pages", None) is not None and self.pages.currentWidget() is getattr(self, "photo_page", None):
            self._library_refresh_pending = True
        else:
            self._refresh_tree_counts()
            self._refresh_current_view()

    def _on_photo_tags_changed(self, path: str):
        """Теги изменены в просмотрщике — обновить кэш, карточку и панель тегов."""
        self._invalidate_search_cache()
        self.model.refresh_metadata([path])
        self.tag_panel.refresh()
        viewer_open = (
            getattr(self, "pages", None) is not None
            and self.pages.currentWidget() is getattr(self, "photo_page", None)
        )
        tree_mode = getattr(self.tree, "mode", "tree")
        if tree_mode == "tag":
            self._rebuild_tree()
            if not viewer_open:
                self._lib_ctrl.load_tagged(
                    self._current_folder, self._sort, self._sort_desc, self._min_rating
                )
        if viewer_open and (self._search_text.strip() or tree_mode == "tag"):
            # Поиск ищет и по тегам; теговый фильтр тоже мог измениться.
            # Обновляем ленту при возврате, не сбрасывая модель под просмотрщиком.
            self._library_refresh_pending = True
        elif not viewer_open and self._search_text.strip():
            self._refresh_current_view()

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
            t("delete_files_question_fmt", "Удалить {count} файл(ов) в корзину?").format(count=len(paths)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        succeeded, failed = move_to_recycle_bin(paths)
        if succeeded:
            page = getattr(self, "photo_page", None)
            if page is not None and self.pages.currentWidget() is page:
                # Зафиксировать deletedIndex до перезагрузки модели/ленты.
                page.note_paths_deleted(succeeded)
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
            self._invalidate_search_cache()
            self.statusBar().showMessage(t("to_trash_count_fmt", "В Корзину: {count}").format(count=len(succeeded)), 6000)
        if failed:
            self.statusBar().showMessage(
                t("to_trash_partial_fmt", "В Корзину: {ok}, не удалось: {failed}").format(ok=len(succeeded), failed=len(failed)), 6000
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
            on_properties=lambda: self._show_properties(selected),
        )
        _safe_exec(menu, self.grid.mapToGlobal(pos))

    def _show_properties(self, paths: list[str] | None = None):
        selected = list(paths or self._selected_photo_paths())
        if not selected:
            return
        dlg = PropertiesDialog(self.catalog, selected, self)
        dlg.exec()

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
        
        target = QFileDialog.getExistingDirectory(self, t("choose_dest_folder", "Выберите папку назначения"))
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
            # Для файлов, принесённых извне (их ещё не было в каталоге),
            # move_photos вставляет строку с size=0/mtime=0. Сразу подтягиваем
            # реальные размер и mtime, иначе карточка показывает 0 Б, а hash
            # не сможет обработать файл до следующего скана.
            for _old, dest in moves:
                try:
                    st = os.stat(dest)
                    self.catalog.upsert_photos([{
                        "path": dest,
                        "folder": os.path.dirname(dest),
                        "name": os.path.basename(dest),
                        "size": int(st.st_size),
                        "mtime": int(st.st_mtime),
                    }])
                except Exception:
                    logger.debug("moved file stat/upsert failed: %s", dest, exc_info=True)
            self._invalidate_search_cache()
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
                t("search_truncated_fmt", "Показаны первые {count} результатов (всего больше)").format(count=SEARCH_MAX_RESULTS), 8000
            )














    def _open_settings(self):
        """Настройки вынесены в app/ui/settings_dialog.py (этап 1 рефакторинга)."""
        from app.ui.settings_dialog import open_settings

        return open_settings(self)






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
            # диалог меняет БД сразу (не только по OK), поэтому обновляем
            # панель тегов и текущую ленту в любом случае
            self._on_tags_changed()

    def _open_tags_dialog(self, paths) -> bool:
        """Диалог тегов для одного или нескольких фото. True — изменения применены."""
        if isinstance(paths, str):
            paths = [paths]
        paths = [p for p in (paths or []) if p]
        if not paths:
            return False
        dlg = TagsDialog(self.catalog, paths, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            self._invalidate_search_cache()
            self.model.refresh_metadata(paths)
            self._refresh_tags()
            return True
        return False

    def _refresh_tags(self):
        """Перечитать список тегов (после назначения/удаления/скана)."""
        self.tag_panel.refresh()
        if getattr(self.tree, "mode", "tree") == "tag":
            self._rebuild_tree()
            # сохраняем выбранную папку в режиме «Папки с тегами»:
            # load_tagged(None) показывал всю библиотеку при выбранной папке
            self._lib_ctrl.load_tagged(
                self._current_folder, self._sort, self._sort_desc, self._min_rating
            )

    def _open_folder_manager(self):
        from app.views.folder_manager import FolderManagerDialog
        dlg = FolderManagerDialog(self.catalog, self, settings=self.settings)
        dlg.scanSettingsChanged.connect(self._apply_scan_settings)
        dlg.scanRequested.connect(
            lambda path: self._scan_root(path, full=False, select=False)
        )
        dlg.exec()
        # В менеджере могли удалить папку/файлы из базы или изменить режим скана
        self._invalidate_search_cache()
        if self._current_folder:
            cur = self._current_folder
            roots = self.catalog.list_roots()
            if not os.path.isdir(cur) or not any(_is_under(cur, r["path"]) for r in roots):
                self._current_folder = None
        self._rebuild_tree()
        self._refresh_current_view()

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
        raw_files = [p for p in paths if not os.path.isdir(p)]
        from app.imaging import is_supported
        files = [p for p in raw_files if is_supported(p)]
        skipped = len(raw_files) - len(files)
        if not files:
            if skipped:
                self.statusBar().showMessage(
                    t("unsupported_drop_fmt", "Пропущено неподдерживаемых файлов: {count}").format(count=skipped),
                    5000,
                )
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

        status = t("moved_to_folder_fmt", "Перемещено в «{folder}»: {count}").format(
            folder=os.path.basename(target) or target, count=len(moves)
        )
        if removed:
            status += t("removed_empty_folders_fmt", ", удалено пустых папок: {count}").format(count=len(removed))
        self.statusBar().showMessage(status, 8000)
        request = getattr(self, "_request_new_photo_processing", None)
        if callable(request):
            request()

        self._refresh_after_folder_change()

