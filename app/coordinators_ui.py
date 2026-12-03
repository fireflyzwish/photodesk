"""Построение интерфейса MainWindow и event-обработчики Qt.

Вынесено из ``MainWindow`` на этапе 5 архитектурного рефакторинга.
Методы остаются методами одного объекта (миксин), поэтому порядок
инициализации виджетов и signal-связи не меняются.
"""

from __future__ import annotations

import logging
import os
import threading

from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    LineEdit,
    SegmentedToggleToolItem,
    SegmentedToggleToolWidget,
)
from qfluentwidgets import (
    Theme as FluentTheme,
)
from qfluentwidgets import (
    setTheme as setFluentTheme,
)
from qfluentwidgets import (
    setThemeColor as setFluentThemeColor,
)

from app import theme
from app.config import as_int
from app.coordinators_maintenance import _MenuJobThread
from app.hashservice import HashService
from app.i18n import t
from app.library_controller import LibraryController
from app.mixins_base import MixinBase
from app.models import PhotoListModel
from app.scan_controller import ScanController
from app.search_controller import SEARCH_DEBOUNCE_MS, SearchController
from app.ui.task_queue import _TaskQueuePanel
from app.views.folder_tree import FolderTree, list_icon, rating_icon, tag_icon, tree_icon
from app.views.photo_grid import PhotoGridView
from app.views.photo_page import PhotoPage
from app.views.tags import TagPanel

logger = logging.getLogger(__name__)


class MainWindowUIMixin(MixinBase):
    def _show_integrity_warning(self, result: str):
        QMessageBox.warning(
            self, t('ui_69a6684a1e47', "Проверка базы данных"),
            f"Обнаружена проблема целостности БД: {result}\n\n"
            "Рекомендуется восстановить из бэкапа (Сервис → Инструменты).",
            QMessageBox.StandardButton.Ok,
        )
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_task_queue()
    def showEvent(self, event):
        super().showEvent(event)
        self._position_task_queue()
    def _position_task_queue(self):
        if not hasattr(self, "_task_queue"):
            return
        panel = self._task_queue
        margin = 12
        # setFixedWidth() в свёрнутом состоянии затирает minimum/maximumWidth —
        # поэтому при каждом переходе восстанавливаем их явно, иначе панель
        # навсегда остаётся шириной заголовка (~120 px).
        if panel.isExpanded():
            panel.setMinimumWidth(420)
            panel.setMaximumWidth(900)
            panel_width = max(420, min(900, int(self.width() * 0.38)))
        else:
            panel.setMinimumWidth(0)
            panel.setMaximumWidth(16777215)
            panel_width = max(120, panel.collapsedWidth())
        panel.setFixedWidth(panel_width)
        panel.sync_scroll_width()
        x = max(margin, self.width() - panel.width() - margin)
        # above status bar
        status_h = self.statusBar().height() if self.statusBar() else 0
        y = max(margin, self.height() - panel.height() - status_h - margin)
        panel.move(x, y)
        panel.raise_()
    def dragEnterEvent(self, event):  # noqa: N802
        """Папку можно перетащить в окно, чтобы добавить её как корень."""
        if not self._closing and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)
    def dragMoveEvent(self, event):  # noqa: N802
        if not self._closing and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)
    def dropEvent(self, event):  # noqa: N802
        if self._closing:
            event.ignore()
            return
        folders = [
            u.toLocalFile()
            for u in event.mimeData().urls()
            if u.isLocalFile() and os.path.isdir(u.toLocalFile())
        ]
        if not folders:
            event.ignore()
            return
        for folder in folders:
            self._scan_root(folder, select=True)
        event.acceptProposedAction()
        self.statusBar().showMessage(f"Добавлено папок: {len(folders)}", 5000)
    def _build_menu(self):
        bar = self.menuBar()

        file_menu = bar.addMenu("Файл")
        open_act = QAction(t('ui_d149582cec59', "Открыть папку…"), self)
        open_act.triggered.connect(self._open_folder_dialog)
        file_menu.addAction(open_act)
        file_menu.addSeparator()
        del_act = QAction(t('ui_81fe5bce7000', "Удалить выбранное"), self)
        del_act.triggered.connect(self._delete_selected)
        file_menu.addAction(del_act)
        file_menu.addSeparator()
        exit_act = QAction(t('ui_c42457057d1a', "Выход"), self)
        exit_act.triggered.connect(self.close)
        file_menu.addAction(exit_act)

        # «Вид» — подменю для файлов и папок: сортировка + порядок отображения
        self._view_menu = bar.addMenu("Вид")

        # вместо клавиши F11: полноэкранный режим доступен из меню
        fullscreen_act = QAction(t('ui_014461c4a327', "Полноэкранный просмотр"), self)
        fullscreen_act.triggered.connect(lambda: self.photo_page._toggle_fullscreen())
        self._view_menu.addAction(fullscreen_act)
        self._view_menu.addSeparator()

        files_menu = self._view_menu.addMenu("Файлы")
        self._sort_group = QActionGroup(self)
        self._sort_actions = {}
        for key, label in (("name", "По имени"), ("date", "По дате"), ("size", "По размеру")):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "name")
            act.triggered.connect(lambda _=False, k=key: self._set_sort(k))
            self._sort_group.addAction(act)
            files_menu.addAction(act)
            self._sort_actions[key] = act

        files_menu.addSeparator()
        self._sort_dir_group = QActionGroup(self)
        self._sort_asc_act = QAction(t('ui_a67f9c288678', "По возрастанию"), self, checkable=True)
        self._sort_desc_act = QAction(t('ui_e13ca2f9c43f', "По убыванию"), self, checkable=True)
        self._sort_asc_act.setChecked(True)
        self._sort_dir_group.addAction(self._sort_asc_act)
        self._sort_dir_group.addAction(self._sort_desc_act)
        self._sort_asc_act.triggered.connect(lambda: self._set_sort_dir(False))
        self._sort_desc_act.triggered.connect(lambda: self._set_sort_dir(True))
        files_menu.addAction(self._sort_asc_act)
        files_menu.addAction(self._sort_desc_act)

        # «Папки» — та же структура, что у «Файлов»: сортировка, разделитель,
        # порядок. Панель слева больше не содержит своих списков сортировки.
        folders_menu = self._view_menu.addMenu("Папки")
        self._folder_sort_group = QActionGroup(self)
        self._folder_sort_actions = {}
        for key, label in (
            ("name", "По имени"),
            ("date", "По дате"),
            ("size", "По размеру"),
            ("count", "По количеству"),
        ):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "name")
            act.triggered.connect(lambda _=False, k=key: self._set_folder_sort(k))
            self._folder_sort_group.addAction(act)
            folders_menu.addAction(act)
            self._folder_sort_actions[key] = act

        folders_menu.addSeparator()
        self._folder_dir_group = QActionGroup(self)
        self._folder_asc_act = QAction(t('ui_a67f9c288678', "По возрастанию"), self, checkable=True)
        self._folder_desc_act = QAction(t('ui_e13ca2f9c43f', "По убыванию"), self, checkable=True)
        self._folder_asc_act.setChecked(True)
        self._folder_dir_group.addAction(self._folder_asc_act)
        self._folder_dir_group.addAction(self._folder_desc_act)
        self._folder_asc_act.triggered.connect(lambda: self._set_folder_sort_dir(False))
        self._folder_desc_act.triggered.connect(lambda: self._set_folder_sort_dir(True))
        folders_menu.addAction(self._folder_asc_act)
        folders_menu.addAction(self._folder_desc_act)

        # «Размер эскизов»
        size_menu = bar.addMenu("Размер эскизов")
        self._size_group = QActionGroup(self)
        self._size_actions = {}
        for key, label in (("small", "Маленькие"), ("medium", "Средние"), ("large", "Большие"), ("huge", "Огромные")):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "medium")
            act.triggered.connect(lambda _=False, k=key: self._set_thumb_size(k))
            self._size_group.addAction(act)
            size_menu.addAction(act)
            self._size_actions[key] = act

        # «Тема»
        theme_menu = bar.addMenu("Тема")
        self._theme_group = QActionGroup(self)
        self._theme_actions = {}
        for key, label in (("light", "Светлая"), ("dark", "Тёмная")):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "dark")
            act.triggered.connect(lambda _=False, k=key: self._set_theme(k))
            self._theme_group.addAction(act)
            theme_menu.addAction(act)
            self._theme_actions[key] = act

        service_menu = bar.addMenu("Сервис")

        # --- Настройки ---
        settings_act = QAction(t('ui_9d861982b098', "Настройки…"), self)
        settings_act.setStatusTip(t('ui_399333bd1a08', "Общие настройки приложения"))
        settings_act.triggered.connect(self._open_settings)
        service_menu.addAction(settings_act)

        # --- Инструменты ---
        tools_menu = service_menu.addMenu("Инструменты")
        self._dup_act = QAction(t('ui_3e4348aa06a6', "Поиск дубликатов"), self)
        self._dup_act.setStatusTip(
            t('ui_711ec825e929', "Найти одинаковые и похожие фото по библиотеке или текущей папке")
        )
        self._dup_act.triggered.connect(self._open_duplicates)
        tools_menu.addAction(self._dup_act)

        cleanup_act = QAction(t('ui_ccc2a98d1bab', "Удаление пустых директорий…"), self)
        cleanup_act.setStatusTip(
            t('ui_99a9f078fda8', "Найти и удалить пустые папки внутри отслеживаемых корней")
        )
        cleanup_act.triggered.connect(self._cleanup_empty_dirs)
        tools_menu.addAction(cleanup_act)

        tools_menu.addSeparator()
        cache_act = QAction(t('ui_bbfe58414003', "Очистить кэш миниатюр…"), self)
        cache_act.setStatusTip(t('ui_d63d471adfc1', "Удалить старые миниатюры, если кэш превышает лимит"))
        cache_act.triggered.connect(self._enforce_thumb_cache_limit)
        tools_menu.addAction(cache_act)

        ml_errors_act = QAction(t('ui_e7c125c3cf10', "Ошибки ML-индексации…"), self)
        ml_errors_act.setStatusTip(
            t('ui_97560f5edad1', "Файлы, которые не удалось превратить в ML-векторы, и причины")
        )
        ml_errors_act.triggered.connect(self._open_ml_errors)
        tools_menu.addAction(ml_errors_act)

        tools_menu.addSeparator()
        compress_act = QAction(t('ui_de377f1123b3', "Сжать старые миниатюры (WebP)"), self)
        compress_act.triggered.connect(self._compress_old_thumbs)
        tools_menu.addAction(compress_act)

        tools_menu.addSeparator()
        backup_act = QAction(t('ui_575f9cb05ccd', "Создать бэкап БД сейчас"), self)
        backup_act.setStatusTip(t('ui_83d4e964842a', "Создать резервную копию catalog.db и similarity.db"))
        backup_act.triggered.connect(self._backup_now)
        tools_menu.addAction(backup_act)

        restore_act = QAction(t('ui_dffdb9ce0e31', "Восстановить из бэкапа…"), self)
        restore_act.setStatusTip(t('ui_f454f4baed65', "Восстановить БД из файла бэкапа (требуется перезапуск)"))
        restore_act.triggered.connect(self._restore_backup)
        tools_menu.addAction(restore_act)

        # --- Менеджер папок ---
        fm_act = QAction(t('ui_ad28088187da', "Менеджер папок…"), self)
        fm_act.setStatusTip(t('ui_a8b68a94889f', "Режимы сканирования папок (как в Picasa Folder Manager)"))
        fm_act.triggered.connect(self._open_folder_manager)
        service_menu.addAction(fm_act)

        # --- Менеджер тегов ---
        tags_act = QAction(t('ui_ea52fbd7834b', "Менеджер тегов…"), self)
        tags_act.setStatusTip(t('ui_4821d072a119', "Управление тегами (создание, переименование, удаление)"))
        tags_act.triggered.connect(self._tags_or_tag_manager)
        service_menu.addAction(tags_act)
        self._tag_manager_act = tags_act

        help_menu = bar.addMenu("Справка")
        about_act = QAction(t('ui_3da0b9ef719f', "О программе"), self)
        about_act.triggered.connect(self._show_about)
        help_menu.addAction(about_act)
    def _build_ui(self):
        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        panel = QFrame()
        panel.setObjectName("panel")
        # fixed width делал разделитель мёртвым и обесценивал
        # splitter.saveState()/restoreState(): пользователь не мог изменить
        # ширину панели, а сохранённое состояние игнорировалось
        panel.setMinimumWidth(200)
        panel.setMaximumWidth(480)
        panel_l = QVBoxLayout(panel)
        panel_l.setContentsMargins(8, 8, 8, 8)
        panel_l.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(4)
        self._panel_title = QLabel(t('ui_38ee4ea3f9e8', "Папки"))
        self._panel_title.setObjectName("panelHeader")
        self._panel_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._panel_title.setMinimumWidth(0)
        header.addWidget(self._panel_title)
        header.addStretch(1)
        panel_l.addLayout(header)

        self.tree_mode_switch = SegmentedToggleToolWidget()
        list_item = SegmentedToggleToolItem()
        list_item.setIcon(list_icon())
        list_item.setToolTip(t('ui_74346635c746', "Список папок"))
        tree_item = SegmentedToggleToolItem()
        tree_item.setIcon(tree_icon())
        tree_item.setToolTip(t('ui_a8a1d7fbd28e', "Древо папок"))
        tag_item = SegmentedToggleToolItem()
        tag_item.setIcon(tag_icon())
        tag_item.setToolTip(t('ui_5e52520af44e', "Теги"))
        rating_item = SegmentedToggleToolItem()
        rating_item.setIcon(rating_icon())
        rating_item.setToolTip(t('ui_4fc3f5b6a6f7', "Оценённые фото"))
        self.tree_mode_switch.addWidget("list", list_item, lambda: self._set_tree_mode("list"))
        self.tree_mode_switch.addWidget("tree", tree_item, lambda: self._set_tree_mode("tree"))
        self.tree_mode_switch.addWidget("tag", tag_item, lambda: self._set_tree_mode("tag"))
        self.tree_mode_switch.addWidget("rating", rating_item, lambda: self._set_tree_mode("rating"))
        self.tree_mode_switch.setCurrentItem("tree")
        # отдельная строка: при узкой панели (свежий конфиг AppImage) заголовок
        # «Стартовая страница» вытеснял переключатель видов за границы панели
        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(4)
        mode_row.addWidget(self.tree_mode_switch)
        mode_row.addStretch(1)
        panel_l.addLayout(mode_row)

        self.tree = FolderTree()
        self.tree.setObjectName("folderTree")
        self.tree.folderSelected.connect(self._on_folder_selected)
        self.tree.filesDropped.connect(self._on_files_dropped)
        self.tree.folderContextMenuRequested.connect(self._on_folder_context_menu)
        self.tag_panel = TagPanel(self.catalog)
        self.tag_panel.tagSelected.connect(self._on_tag_selected)
        self.tag_panel.tagsChanged.connect(self._on_tags_changed)
        # список папок / древо папок / теги — три вида одной панели
        self.panel_stack = QStackedWidget()
        self.panel_stack.addWidget(self.tree)
        self.panel_stack.addWidget(self.tag_panel)
        panel_l.addWidget(self.panel_stack, 1)

        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(0)

        toolbar = QWidget()
        toolbar.setObjectName("toolbar")
        toolbar_l = QHBoxLayout(toolbar)
        toolbar_l.setContentsMargins(12, 8, 12, 8)
        toolbar_l.setSpacing(10)
        # слайдер размера эскизов (как в Picasa: рядом с поиском, вверху)
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(0, 3)
        self.size_slider.setSingleStep(1)
        self.size_slider.setPageStep(1)  # клик по дорожке = один шаг, а не прыжок в конец
        self.size_slider.setTickInterval(1)
        self.size_slider.setValue(1)
        self.size_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.size_slider.setFixedWidth(110)
        self.size_slider.setToolTip(t('ui_0526c3eea05d', "Размер эскизов"))
        toolbar_l.addWidget(self.size_slider)
        self.search = LineEdit()
        self.search.setAccessibleName("Поиск фото")
        self.search.setPlaceholderText(t('ui_9fbeb9103feb', "Поиск по имени файла или папке…"))
        self.search.setClearButtonEnabled(True)
        # поиск — с паузой после ввода: на большой базе каждый символ запускал бы
        # запрос; очистка поля применяется сразу
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._flush_search)
        self.search.textChanged.connect(self._on_search_text_changed)
        toolbar_l.addWidget(self.search, 1)
        right_l.addWidget(toolbar)

        # полоса статистики над сеткой (референс Picasa: «Displaying…»)
        self.stats_bar = QWidget()
        self.stats_bar.setObjectName("statsBar")
        stats_l = QHBoxLayout(self.stats_bar)
        stats_l.setContentsMargins(12, 6, 12, 6)
        stats_l.setSpacing(12)
        self.stats_label = QLabel("")
        self.stats_label.setObjectName("statsLabel")
        stats_l.addWidget(self.stats_label, 1)
        self.stats_bar.hide()
        right_l.addWidget(self.stats_bar)
        # подключение после начального setValue, чтобы не сработать на старте
        self.size_slider.valueChanged.connect(self._on_size_slider)

        self.stack = QStackedWidget()
        self.empty = QWidget()
        self.empty.setObjectName("emptyPage")
        empty_l = QVBoxLayout(self.empty)
        hint = QLabel(t('ui_ecb7c6a5595c', "Откройте папку (Файл → Открыть папку…)\nили перетащите её в окно"))
        hint.setObjectName("emptyHint")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_l.addWidget(hint)
        self.grid = PhotoGridView()
        self.grid.setObjectName("photoGrid")
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.grid)
        right_l.addWidget(self.stack, 1)

        self.splitter.addWidget(panel)
        self.splitter.addWidget(right)
        self.splitter.setSizes([260, 900])  # сохраняем прежнюю стартовую ширину
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)

        self.pages = QStackedWidget()
        library_page = QWidget()
        library_l = QVBoxLayout(library_page)
        library_l.setContentsMargins(0, 0, 0, 0)
        library_l.addWidget(self.splitter, 1)
        self.pages.addWidget(library_page)

        self.setCentralWidget(self.pages)
        self.setStatusTip(t('ui_398c7d4f7b0d', "Готово"))

        self.model = PhotoListModel(self.thumbs_dir, budget_mb=self._thumb_ram_budget())
        self.model.catalog = self.catalog
        self.model.thumb_cache_limit = self._thumb_cache_limit()
        self.model._page_size = as_int(self.settings.value("view/prefetch_count", 2000), 2000)
        self.model.thumbRequested.connect(self._on_thumb_requested)
        self.model.modelAboutToBeReset.connect(self._on_model_about_to_reset)
        self.model.modelReset.connect(self._on_model_reset_restore)

        self._lib_ctrl = LibraryController(self.catalog, self.model, self)
        self._search_ctrl = SearchController(self.catalog, self.model, self)
        self._lib_ctrl.overviewReady.connect(self._apply_overview)
        self._lib_ctrl.folderReady.connect(self._apply_folder_view)
        self._lib_ctrl.tagReady.connect(self._apply_tag_view)
        self._lib_ctrl.ratedReady.connect(self._apply_rated_view)
        self._lib_ctrl.taggedReady.connect(self._apply_tagged_view)
        self._lib_ctrl.titleChanged.connect(lambda t: self._panel_title.setText(t))
        self._search_ctrl.searchReady.connect(self._apply_search_results)
        self._search_ctrl.titleChanged.connect(lambda t: self._panel_title.setText(t))
        self.grid.setModel(self.model)
        self.grid.verticalScrollBar().valueChanged.connect(
            lambda _v: QTimer.singleShot(50, self._request_visible_thumbs)
        )
        self.grid.openRequested.connect(self._open_photo)
        self.grid.sectionOpenRequested.connect(self._open_folder_in_explorer)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._on_grid_context_menu)

        self.photo_page = PhotoPage(self.model)
        self.photo_page.backRequested.connect(self._back_to_library)
        self.photo_page.currentIndexChanged.connect(self._on_photo_index_changed)
        self.photo_page.photoEdited.connect(self._on_photo_edited)
        self.photo_page.ratingChanged.connect(self._on_photo_rated)
        self.pages.addWidget(self.photo_page)

        self._current_folder: str | None = None
        self._current_tag = ""  # выбранный тег панели ('' — не выбран)
        self._all_tags_view = False  # лента «Все теги» (только фото с тегами)
        self._dup_page = None  # страница «Поиск дубликатов» (лениво)
        self._dup_phase = ""
        self._page_before_dup = None
        self._sort = "name"
        self._sort_desc = False
        self._folder_sort = "name"
        self._folder_sort_desc = False
        self._thumb_size_key = "medium"
        self._thumb_size_px = 256
        self._search_text = ""
        self._search_folders: set[str] = set()
        self._search_match_counts: dict[str, int] = {}
        self._search_sel_model = None
        self._selected_paths: list[str] = []
        self._view_elapsed = 0.0
        self._startup_done = False
        self._user_navigated = False
        self._start_page_active = False
        self._failed_thumbs: set[str] = set()
        self._folder_aggregates = None  # кэш счётчиков/размеров/дат папок
        self._aggregates_thread = None
        self._maintenance_threads = []
        self._menu_jobs: list[_MenuJobThread] = []
        self._closing = False
        self._aggregates_lock = threading.Lock()
        self._aggregates_refresh_pending = False
        # фильтрация дерева по результатам поиска
        # фоновое авто-обновление базы
        self._pending_select_root: str | None = None
        self._scanning_roots: set[str] = set()
        # К _OpThread обращается из фонового QThread: обычный set между
        # потоками — логическая гонка при отмене скана.
        self._scanning_roots_lock = threading.RLock()
        self._scan_modes: dict[str, bool] = {}  # корень → идёт полное сканирование
        self._scan_visited: dict[str, int] = {}  # корень → сколько папок пройдено
        self._reading_dirs: set[str] = set()  # папки, читаемые быстрым сканом
        self._last_scan_done = ""
        self._last_hash_done = ""
        self._scan_ctrl = ScanController(
            self.settings, self.catalog, self._scan_root, parent=self
        )
        self._apply_scan_settings()
        # автоскан/хеширование запускаются в _startup_load (после показа окна)

        self.setAcceptDrops(True)
        status = QStatusBar()
        self.setStatusBar(status)
        # индикатор фонового обновления базы (только текст; прогресс-бар
        # дублируется в «Очереди задач», поэтому здесь его нет)
        self._scan_lbl = QLabel("")
        status.addPermanentWidget(self._scan_lbl)
        self._task_queue = _TaskQueuePanel(self)
        self._task_queue.taskCancelled.connect(self._on_task_cancelled)
        self._task_queue.taskPauseRequested.connect(self._on_task_pause_requested)
        self._task_queue.closed.connect(self._on_task_queue_closed)
        self._task_queue.hide()
        self._hash_done_total = (0, 0)
        # пользователь отменил хеширование из очереди: не запускать его снова
        # автоматически после окончания сканирования
        self._hash_cancel_requested = False
        self._hash_svc = HashService(self.catalog)
        self._hash_svc.progress.connect(self._on_hash_progress)
        self._hash_svc.stateChanged.connect(self._on_hash_state)
    def _restore_state(self):
        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(QByteArray(geometry))
            # защита от повреждённой/нулевой геометрии (окно 10x10 и т.п.)
            if self.width() < 400 or self.height() < 300:
                self.resize(1280, 800)
                self.settings.remove("geometry")
        splitter_state = self.settings.value("splitter")
        if splitter_state:
            self.splitter.restoreState(QByteArray(splitter_state))
        tree_mode = self.settings.value("tree_mode", "tree")
        if tree_mode not in ("list", "tree", "tag"):
            tree_mode = "tree"
        # явным вызовом: setCurrentItem не дёргает callback переключателя
        self._set_tree_mode(tree_mode)
        self._folder_sort = self.settings.value("folder_sort", "name")
        if self._folder_sort not in ("name", "count", "size", "date"):
            self._folder_sort = "name"
        self._folder_sort_desc = str(self.settings.value("folder_sort_dir", "asc")) == "desc"
        for k, act in self._folder_sort_actions.items():
            act.setChecked(k == self._folder_sort)
        self._folder_asc_act.setChecked(not self._folder_sort_desc)
        self._folder_desc_act.setChecked(self._folder_sort_desc)
        # размер карточек тоже запоминаем: при сбросе на «medium» ключи
        # миниатюр не совпали бы с кэшем другого размера — вся сетка
        # ушла бы на перегенерацию из оригиналов при каждом запуске
        thumb_size = self.settings.value("thumb_size", "medium")
        if thumb_size in ("small", "medium", "large", "huge"):
            self._set_thumb_size(thumb_size, refresh=False)
        # сортировка ленты («Вид»): только значение и галочка — перезагрузку
        # не делаем, стартовый _load_overview() уже отработает с ним
        sort = self.settings.value("sort", "name")
        if sort in ("name", "date", "size"):
            self._sort = sort
            for k, act in self._sort_actions.items():
                act.setChecked(k == sort)
        self._sort_desc = str(self.settings.value("sort_dir", "asc")) == "desc"
        self._sort_asc_act.setChecked(not self._sort_desc)
        self._sort_desc_act.setChecked(self._sort_desc)
        # Папка, открытая в прошлый раз: closeEvent её сохраняет, но раньше
        # никто не читал — при каждом запуске показывался «Все фото».
        saved_folder = self.settings.value("current_folder", "")
        self._restored_folder = (
            str(saved_folder) if saved_folder and os.path.isdir(str(saved_folder)) else None
        )
        # Перестройка дерева (тысячи папок) откладывается до показа окна,
        # иначе старт виснет на несколько секунд.
        self._restore_tree_pending = True
    def _set_tree_mode(self, mode: str):
        """Режим левой панели: список папок / древо папок / теги."""
        if mode not in ("list", "tree", "tag", "rating"):
            mode = "tree"
        self.settings.setValue("tree_mode", mode)
        self.settings.sync()
        # setCurrentItem не вызывает callback — рекурсии нет
        self.tree_mode_switch.setCurrentItem(mode)
        self.tree.setMode(mode)
        self.panel_stack.setCurrentWidget(self.tree)
        if mode == "rating":
            self._panel_title.setText(t('ui_4fc3f5b6a6f7', "Оценённые фото"))
        elif mode == "tag":
            self._panel_title.setText(t('ui_879e94c01620', "Папки с тегами"))
        else:
            self._panel_title.setText(t('ui_38ee4ea3f9e8', "Папки"))
        if mode in ("rating", "tag"):
            self._rebuild_tree()
            if mode == "rating":
                self._lib_ctrl.load_rated(None, self._sort, self._sort_desc)
            else:
                self._lib_ctrl.load_tagged(None, self._sort, self._sort_desc)
        else:
            # возврат из тегов/оценок: дерево хранило отфильтрованный список,
            # поэтому перестраиваем его заново по всем папкам
            self._rebuild_tree()
            if self._current_folder:
                self._lib_ctrl.on_folder_selected(
                    self._current_folder, self._sort, self._sort_desc
                )
    def _open_ml_errors(self):
        """Показать файлы, которые ML-индексатор не смог обработать."""
        from app.views.ml_errors import MlErrorsDialog

        dlg = MlErrorsDialog(self.catalog, self)
        dlg.exec()

    def _set_theme(self, key: str):
        """Переключить тему оформления (светлая/тёмная) и сохранить выбор."""
        if key not in ("dark", "light"):
            key = "dark"
        self.settings.setValue("theme", key)
        self.settings.sync()
        palette = theme.set_theme(key)
        self.setStyleSheet(theme.build_qss(palette))
        try:
            setFluentTheme(
                FluentTheme.LIGHT if key == "light" else FluentTheme.DARK
            )
            setFluentThemeColor(palette["accent"])
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        # подложка просмотрщика и дерево перечитывают палитру сами,
        # но фон QGraphicsView задаётся один раз — обновляем явно
        self.photo_page.applyTheme()
        try:
            self._task_queue.apply_theme()
        except Exception:
            logger.debug("task queue theme update failed", exc_info=True)
        dup_page = getattr(self, "_dup_page", None)
        if dup_page is not None:
            try:
                dup_page.applyTheme()
            except Exception:
                logger.debug("duplicates theme update failed", exc_info=True)
        # дерево: пересобрать иконки/цвета под новую палитру
        folders = self._visible_folders()
        if folders:
            self.tree.rebuild(folders, self._folder_sort, self._folder_sort_desc)
            if self._current_folder:
                self.tree.select_path(self._current_folder)
        # дерево-режим списка рисует иконки режимов в заголовке панели
        for k, icon in (
            ("list", list_icon()),
            ("tree", tree_icon()),
            ("tag", tag_icon()),
            ("rating", rating_icon()),
        ):
            item = self.tree_mode_switch.widget(k)
            if item is not None:
                item.setIcon(icon)
        for k, act in self._theme_actions.items():
            act.setChecked(k == key)
