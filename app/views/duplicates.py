"""Страница «Поиск дубликатов» в главном окне: точные копии (SHA-256)
и похожие фото (dHash с поддержкой поворотов), по механизму digiKam.
"""

import logging
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import (
    QItemSelectionModel,
    QObject,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QLabel,
    QMenu,
    QMessageBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app import theme
from app.catalog import Catalog
from app.config import as_bool, as_int, settings
from app.duplicate_search import (
    DuplicateSearchController,
)
from app.duplicates_presenter import DuplicatesPresenter
from app.fsutil import move_to_recycle_bin  # noqa: F401 — re-export для скриптовых тестов
from app.hashindex import (
    HashSnapshot,
)
from app.hashing import (
    DEFAULT_SIMILAR_THRESHOLD,
    SIMILAR_MAX_THRESHOLD,
    dhash_file,
    similarity_pct,
)
from app.i18n import t
from app.imaging import process_image
from app.models import ROW_PHOTO, PhotoListModel
from app.ui.context_menus import ContextMenuFactory, _open_in_explorer, _safe_exec, ensure_selection_on_right_click
from app.views.duplicates_cache import DuplicatesCacheMixin
from app.views.duplicates_clustering import DuplicatesClusteringMixin
from app.views.duplicates_compare import (
    ImageCompareDialog,
    InlineViewer,
    _ComparePanel,  # noqa: F401  — backwards-compatible re-export for tests
    _InlineThumbSignals,  # noqa: F401
    _InlineThumbTask,  # noqa: F401
)
from app.views.duplicates_feed import DuplicatesFeedMixin
from app.views.duplicates_file_ops import DuplicatesFileOpsMixin
from app.views.duplicates_search import DuplicatesSearchMixin
from app.views.photo_grid import thumb_size_px
from app.views.tags import TagsDialog
from app.workers import thumb_dest_for

logger = logging.getLogger(__name__)

_ORIGINAL_QMENU_EXEC = QMenu.exec
_CACHE_BATCH = 200
HASH_WORKERS = 4            # потоки хеширования внутри поиска
INLINE_HASH_LIMIT = 3000    # столько нехешированных файлов поиск досчитает сам; больше — фон
_ROLE_PATH = int(Qt.ItemDataRole.UserRole)
_ROLE_SORT = int(Qt.ItemDataRole.UserRole) + 1  # ключ сортировки столбца


class _GroupsTree(QTreeWidget):
    """Дерево групп, принимающее дроп карточек (перегруппировка).

    Используется для вкладки «Похожие»: перетащенный на группу файл переносится
    в неё. Цель — корневая (top-level) группа под курсором.
    """

    photosRegrouped = Signal(list, list)  # (пути файлов, пути целевой группы)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        # сами элементы дерева не тянем — только принимаем дропы из ленты
        self.setDragDropMode(QTreeWidget.DragDropMode.DropOnly)

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            # acceptProposedAction обязателен, иначе Qt показывает
            # запрещающий курсор и dropEvent не вызывается
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):  # noqa: N802
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        paths = [
            u.toLocalFile()
            for u in event.mimeData().urls()
            if u.isLocalFile() and u.toLocalFile()
        ]
        item = self.itemAt(event.position().toPoint())
        while item is not None and item.parent() is not None:
            item = item.parent()
        target = list(item.data(0, _ROLE_PATH) or []) if item is not None else []
        if not paths or not target:
            event.ignore()
            return
        event.acceptProposedAction()
        self.photosRegrouped.emit(paths, target)


class _GroupItem(QTreeWidgetItem):
    """Строка группы: сортировка по ключу из _ROLE_SORT, а не по тексту.

    По тексту «10» < «2» и «9 %» > «100 %»; здесь число файлов и процент
    сравниваются как числа, папка — без учёта регистра.
    """

    def __lt__(self, other):
        tree = self.treeWidget()
        col = tree.sortColumn() if tree is not None else 0
        a = self.data(col, _ROLE_SORT)
        b = other.data(col, _ROLE_SORT)
        if a is None or b is None:
            return super().__lt__(other)
        if a != b:
            return a < b
        # при равенстве — второй критерий, чтобы порядок был устойчивым
        alt = 1 if col == 2 else 2
        return self.data(alt, _ROLE_SORT) < other.data(alt, _ROLE_SORT)



class SampleDropWidget(QFrame):
    """Зона перетаскивания образца фото для поиска похожих."""

    fileDropped = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self.lbl = QLabel(t('ui_dc63fa3a89f4', "Перетащите фото-образец сюда\nдля поиска похожих в базе"))
        self.lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.lbl)
        self.apply_theme()

    def apply_theme(self):
        pal = theme.current()
        self.setStyleSheet(
            "QFrame { "
            f"border: 2px dashed {pal['card_border']}; "
            "border-radius: 6px; background: transparent; } "
            f"QFrame:hover {{ border-color: {pal['accent']}; }}"
        )
        self.lbl.setStyleSheet(f"color: {pal['muted']}; font-size: 11px; border: none;")

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                p = url.toLocalFile()
                if os.path.isfile(p):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent):
        for url in event.mimeData().urls():
            p = url.toLocalFile()
            if os.path.isfile(p):
                self.fileDropped.emit(p)
                break


class _SearchSignals(QObject):
    phase = Signal(str)
    progress = Signal(int, int, str)
    exactReady = Signal(list)
    similarReady = Signal(list)
    finished = Signal(bool)


class _BackgroundThread(QThread):
    """Тонкая обёртка над QThread для запуска произвольной функции.

    Заменяет «голые» ``threading.Thread`` в странице поиска дубликатов,
    чтобы жизненный цикл потока управлялся Qt и корректно дожидался
    завершения в ``_stop_search``.
    """

    def __init__(self, target, args=()):
        super().__init__()
        self._target = target
        self._args = args if args is not None else ()

    def run(self):
        try:
            self._target(*self._args)
        except Exception:  # noqa: BLE001
            import traceback

            traceback.print_exc()


# Потоки, которые не успели завершиться за таймаут _stop_search. Держим ссылки,
# иначе QThread может быть уничтожен во время работы (аварийное завершение).
_DRAINING_THREADS: list[QThread] = []


class DuplicatesPage(DuplicatesCacheMixin, DuplicatesClusteringMixin, DuplicatesFeedMixin, DuplicatesFileOpsMixin, DuplicatesSearchMixin, QWidget):
    _save_signature: tuple[int, int, int, int] | None  # подпись области на время поиска
    backRequested = Signal()
    folderRequested = Signal(str)  # перейти к папке в основной библиотеке
    photosDeleted = Signal(list)
    photosMoved = Signal(list)
    searchingChanged = Signal(bool)  # True — поиск begun, False — завершён
    _thumbReady = Signal(str, str, int, int, str)

    def __init__(
        self,
        catalog: Catalog,
        thumbs_dir: str,
        current_folder: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.catalog = catalog
        self.thumbs_dir = thumbs_dir
        self.current_folder = (
            os.path.normpath(current_folder) if current_folder else None
        )

        self._thumb_pool = ThreadPoolExecutor(max_workers=3)
        self._presenter = DuplicatesPresenter(self)
        # подпись области на время текущего поиска (см. _save_cache)
        self._save_signature = None
        # Новый 3-этапный контроллер поиска (единственный конвейер)
        self._new_ctrl: DuplicateSearchController | None = None
        self._new_ctrl = DuplicateSearchController(catalog, thumbs_dir, parent=self)
        self._new_ctrl.phaseChanged.connect(self._on_phase)
        self._new_ctrl.progressChanged.connect(self._on_progress)
        self._new_ctrl.finished.connect(self._on_new_finished)

        # Состояние поиска (живёт на странице, не в отдельном контроллере)
        self.exact_groups: list[list[str]] = []
        self.similar_groups: list[list[str]] = []
        # Полный (неотфильтрованный) список похожих групп: слайдер порога
        # фильтрует копию, поэтому движение ползунка в обе стороны работает
        # без повторного поиска.
        self._all_similar: list[list[str]] = []
        # Похожести из сохранённого кэша (колонка similarity): path -> % группы.
        # Позволяет фильтровать и показывать реальные проценты после перезапуска,
        # когда контроллер поиска уже не существует.
        self._cache_scores: dict[str, float] = {}
        self._info: dict[str, dict] = {}
        self._checked: set[str] = set()
        self._searched_once = False
        self.searching = False
        self._was_cancelled = False
        self._too_many = False
        # Порог ползунка: сохранённый пользователем (QSettings), при первом
        # запуске — 50 % по умолчанию. Загружается ДО построения UI, чтобы
        # слайдер, подпись и фильтрация результатов сразу опирались на него.
        self._threshold = self._load_threshold_setting()
        self._search_threshold = self._threshold
        self._thr_search_timer = QTimer(self)
        self._thr_search_timer.setSingleShot(True)
        self._thr_search_timer.setInterval(800)
        self._thr_search_timer.timeout.connect(self._rerun_for_threshold)
        logger.debug("loaded threshold from settings: %s", self._threshold)
        self._ref_rule = "folder"
        self._hash_note = ""
        self._partial_note = ""
        self._last_exact_on = True
        self._last_similar_on = True
        self._grid_syncing = False
        self._selected_path = None
        self._sort = "name"
        self._sort_desc = False
        self._thread = None  # совместимость со старыми тестами
        self._save_threads: list[QThread] = []
        self._snap = None  # старый снимок хешей (fallback для перекластеризации)
        self._edges = None  # старые ребра (fallback для перекластеризации)
        self.deleted_paths: list[str] = []

        self._build_ui()
        self._new_ctrl.tabs = self._tabs
        self._thumbReady.connect(self._on_grid_thumb_ready)
        self._connect()
        loaded = self._load_cached_results()
        self._update_views()
        self._update_delete_btn()
        if not loaded:
            self._hash_note_lbl.setText(t('ui_c94e7fe0053e', "Нет сохранённых результатов. Нажмите «Найти»."))
            self._hash_note_lbl.setVisible(True)

    def applyTheme(self):
        """Перекрасить элементы страницы под текущую палитру."""
        try:
            self._sample_drop.apply_theme()
        except Exception:
            logger.debug("sample drop theme update failed", exc_info=True)

    def _build_ui(self):
        from app.views.duplicates_ui import build_duplicates_ui
        build_duplicates_ui(self, GroupsTree=_GroupsTree, SampleDropWidget=SampleDropWidget, InlineViewer=InlineViewer)

    def _connect(self):
        self._tabs.currentChanged.connect(self._on_tab_changed)
        for tree in (self._groups_exact, self._groups_similar):
            tree.currentItemChanged.connect(lambda _cur, _prev, t=tree: self._on_group_selected(t))
            tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tree.customContextMenuRequested.connect(lambda pos, t=tree: self._on_group_context_menu(t, pos))
        self._grid.selectionModel().selectionChanged.connect(self._on_grid_selection_changed)
        self._grid.selectionModel().currentChanged.connect(self._on_grid_current_changed)
        self._grid.openRequested.connect(self._on_grid_open)
        self._grid.sectionOpenRequested.connect(self._show_folder_in_explorer)
        # дроп карточек на ленту — перенос файла в папку целевой секции
        self._grid.sectionDropRequested.connect(self._on_feed_drop)
        self._grid.setSectionDropEnabled(True)
        # перегруппировка: дроп карточки на группу в дереве «Похожие»
        self._groups_similar.photosRegrouped.connect(self._on_regroup)
        self._grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._grid.customContextMenuRequested.connect(self._on_grid_context_menu)
        self._grid_model.thumbRequested.connect(self._on_thumb_requested)
        # Повторный клик по «Найти» должен запускать поиск заново, а не
        # молча возвращаться к уже сохранённому кэшу.
        self._btn_search.clicked.connect(lambda: self._start_search(force=True))
        self._mark_btn.clicked.connect(self._mark_all_in_group)
        self._unmark_btn.clicked.connect(self._unmark_all)
        self._del_btn.clicked.connect(self._delete_checked)
        self._open_btn.clicked.connect(self._show_current_in_folder)
        self._compare_btn.clicked.connect(self._open_compare_dialog)
        self._sample_drop.fileDropped.connect(self._search_by_sample_file)
        for w in (self._rb_library, self._rb_current):
            w.toggled.connect(self._on_options_changed)
            w.toggled.connect(self._save_scope_pref)
        self._thr_timer = QTimer(self)
        self._thr_timer.setSingleShot(True)
        self._thr_timer.setInterval(250)
        self._thr_timer.timeout.connect(self._recluster)
        self._thr_slider.valueChanged.connect(self._on_threshold_changed)
        self._ref_combo.currentIndexChanged.connect(self._on_ref_rule_changed)

    def ensure_search(self):
        if not self.searching and not self._searched_once:
            self._start_search()

    def set_current_folder(self, path):
        path = os.path.normpath(path) if path else None
        changed = path != self.current_folder
        self.current_folder = path
        need_restart = False
        self._rb_library.blockSignals(True)
        self._rb_current.blockSignals(True)
        self._rb_current.setText(
            t("folder_scope_fmt", "Папка: {path}").format(path=path)
            if path else t("folder_not_open", "Папка: не открыта")
        )
        self._rb_current.setEnabled(bool(path))
        if not path and self._rb_current.isChecked():
            self._rb_library.setChecked(True)
            need_restart = True
        self._rb_library.blockSignals(False)
        self._rb_current.blockSignals(False)
        if changed and self._rb_current.isChecked():
            need_restart = True
        if changed and self._searched_once and not self.searching:
            if self._load_cached_results():
                return
            if need_restart:
                self._start_search()
            elif self._info:
                self._rebuild_groups()
        elif need_restart and self._searched_once and not self.searching:
            self._start_search()

    def _stop_search(self):
        self._stop_new_search()

    def shutdown(self):
        """Только при выходе: остановить поиск и закрыть пул миниатюр.

        ThreadPoolExecutor без shutdown() держит потоки до конца процесса;
        уже запущенные задачи продолжают эмитить сигналы в отключённую
        модель, а atexit ждёт всю накопленную очередь.
        """
        if getattr(self, "_viewer", None) is not None:
            self._viewer.shutdown()
        self._stop_search()
        # Дождаться потока поиска: иначе он пишет в каталог и эмитит сигналы
        # уже после закрытия окна.
        ctrl = self._new_ctrl
        if ctrl is not None:
            if not ctrl.stop_and_wait(5.0):
                logger.warning("duplicate search thread still running at shutdown")
        # wait=True критично: задачи эмитят Qt-сигналы в модель, и если пул
        # ещё жив на момент уничтожения QApplication, процесс падает на
        # выходе «pure virtual method called».
        for thread in list(self._save_threads):
            if thread.isRunning() and not thread.wait(2000):
                logger.warning("duplicate cache save still running at shutdown")
        self._thumb_pool.shutdown(wait=True, cancel_futures=True)

    def _scope(self) -> str | None:
        if self._rb_library.isChecked():
            return None
        return self.current_folder

    def _save_scope_pref(self, _checked: bool = False):
        """Запомнить выбранную область поиска (вся библиотека / текущая папка)."""
        try:
            from app.config import settings as _settings

            s = _settings()
            s.setValue(
                "duplicates/scope",
                "library" if self._rb_library.isChecked() else "folder",
            )
            s.sync()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)

    def _on_options_changed(self, _checked: bool):
        if not self.searching and self._searched_once:
            self._start_search()

    def _search_by_sample_file(self, sample_path: str):
        sample_dh = dhash_file(sample_path)
        if not sample_dh:
            QMessageBox.warning(self, t('ui_72aecd9ad856', "Ошибка"), t('ui_eed6c2f6d1c1', "Не удалось прочитать файл-образец."))
            return

        snap = self._snap
        if snap is None:  # поиска ещё не было — берём хеши всей библиотеки из кэша
            snap = HashSnapshot.from_rows(self.catalog.search_rows(None))
        matched_paths = snap.matches_for(sample_dh, self._threshold)

        if not matched_paths:
            QMessageBox.information(
                self, t('ui_2e6e25a562c8', "Поиск по образцу"),
                t("sample_no_matches_fmt", "В базе не найдено похожих файлов для «{name}».").format(
                    name=os.path.basename(sample_path)
                )
            )
            return

        self._ensure_info([matched_paths])
        self._all_similar.insert(0, matched_paths)
        self.similar_groups.insert(0, matched_paths)
        self._tabs.setCurrentIndex(1)
        self._rebuild_groups()
        QMessageBox.information(
            self, t('ui_2e6e25a562c8', "Поиск по образцу"),
            t("sample_found_fmt", "Найдено похожих файлов в базе: {count}").format(
                count=len(matched_paths)
            )
        )

    def _load_threshold_setting(self) -> int:
        """Порог ползунка из настроек; по умолчанию 50 % (DEFAULT_SIMILAR_THRESHOLD)."""
        try:
            val = as_int(
                settings().value(
                    "duplicates/similarity_threshold", DEFAULT_SIMILAR_THRESHOLD
                ),
                DEFAULT_SIMILAR_THRESHOLD,
            )
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            val = DEFAULT_SIMILAR_THRESHOLD
        return max(0, min(SIMILAR_MAX_THRESHOLD, val))

    def _save_threshold_setting(self) -> None:
        """Запомнить порог ползунка — применяется и после перезапуска."""
        try:
            s = settings()
            s.setValue("duplicates/similarity_threshold", int(self._threshold))
            s.sync()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)

    def _on_threshold_changed(self, bits: int):
        self._threshold = bits
        self._thr_val.setText(f"{similarity_pct(bits):.0f} %")
        self._save_threshold_setting()
        # пересборка групп — после паузы, чтобы не считать на каждый шаг ползунка
        self._thr_timer.start()
        # Ослабление порога не может вернуть пары, отсеянные во время поиска,
        # поэтому для «больше результатов» запускаем поиск заново.
        if self._searched_once and bits > self._search_threshold:
            self._thr_search_timer.start()
        else:
            self._thr_search_timer.stop()

    def _rerun_for_threshold(self):
        if not self.searching:
            self._start_new_search()

    def _on_ref_rule_changed(self, _index: int):
        self._ref_rule = self._ref_combo.currentData() or "date"
        if self.searching or not self._info:
            return
        self._recluster()

    # --- локальная логика страницы дубликатов ---

    def _active_groups_tree(self) -> QTreeWidget:
        return self._groups_exact if self._tabs.currentIndex() == 0 else self._groups_similar

    def _rebuild_groups(self):
        self._presenter.rebuild_groups()

    def _fill_groups(self, tree, groups, similar: bool):
        self._presenter.fill_groups(tree, groups, similar)

    def _update_views(self):
        self._tabs.setTabText(0, self._tab_title(t("dup_exact", "Точные"), self.exact_groups, self._last_exact_on))
        self._tabs.setTabText(1, self._tab_title(t("dup_similar", "Похожие"), self.similar_groups, self._last_similar_on))
        self._groups_exact.setVisible(bool(self.exact_groups))
        self._empty_exact.setVisible(not self.exact_groups)
        if not self.exact_groups:
            self._empty_exact.setText(self._empty_text(self._searched_once))
        self._groups_similar.setVisible(bool(self.similar_groups))
        self._empty_similar.setVisible(not self.similar_groups)
        if not self.similar_groups:
            self._empty_similar.setText(self._empty_text(self._searched_once))

    def _tab_title(self, base: str, groups: list, on: bool) -> str:
        if self.searching:
            return f"{base} (…)"
        if not on:
            return t("tab_disabled_fmt", "{base} (выкл)").format(base=base)
        return f"{base} ({len(groups)})"

    def _empty_text(self, on: bool) -> str:
        if self.searching:
            return t("search_in_progress", "Идёт поиск…")
        if not on:
            return t("search_not_started", "Поиск не запускался. Нажмите «Найти» слева.")
        if self._was_cancelled:
            return t("search_cancelled", "Поиск прерван")
        if self._too_many:
            return t("too_many_matches_hint", "Слишком много совпадений при таком пороге — сдвиньте слайдер вправо")
        return t("dup_empty", "Дубликатов не найдено")

    def _on_tab_changed(self, _index: int):
        self._rebuild_feed()

    def set_thumb_size(self, key: str, px: int | None = None):
        """Размер эскизов из общего меню «Вид» — одинаковый для ленты и дубликатов."""
        if key not in ("small", "medium", "large", "huge"):
            return
        if px is None:
            px = thumb_size_px(key)
        self._grid.setCardSize(key)
        self._grid_model.thumb_size = px
        self._rebuild_feed()

    def set_sort(self, key: str, desc: bool = False):
        self._sort = key
        self._sort_desc = desc
        self._rebuild_feed()

    def _on_group_selected(self, tree: QTreeWidget):
        if tree is not self._active_groups_tree():
            return
        item = tree.currentItem()
        paths = set(item.data(0, _ROLE_PATH)) if item is not None else set()
        # отметки действуют только в выбранной группе: при смене группы
        # всё отмеченное в других группах сбрасывается
        if paths:
            self._checked &= paths
        self._rebuild_feed()

    def _sync_grid_selection(self):
        self._grid_syncing = True
        try:
            sel = self._grid.selectionModel()
            sel.clearSelection()
            for row in range(self._grid_model.rowCount()):
                index = self._grid_model.index(row, 0)
                if self._grid_model.data(index, PhotoListModel.RowKindRole) != ROW_PHOTO:
                    continue
                if self._grid_model.data(index, PhotoListModel.PathRole) in self._checked:
                    sel.select(
                        index,
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
        finally:
            self._grid_syncing = False

    def _on_grid_selection_changed(self, _selected, _deselected):
        if self._grid_syncing:
            return
        visible: set[str] = set()
        marked: set[str] = set()
        sel = self._grid.selectionModel()
        for row in range(self._grid_model.rowCount()):
            index = self._grid_model.index(row, 0)
            if self._grid_model.data(index, PhotoListModel.RowKindRole) != ROW_PHOTO:
                continue
            path = self._grid_model.data(index, PhotoListModel.PathRole)
            visible.add(path)
            if sel.isSelected(index):
                marked.add(path)
        self._checked = (self._checked - visible) | marked
        self._update_delete_btn()

    def _on_grid_current_changed(self, current, _prev):
        is_photo = (
            current is not None
            and current.isValid()
            and current.data(PhotoListModel.RowKindRole) == ROW_PHOTO
        )
        self._open_btn.setEnabled(is_photo)
        self._compare_btn.setEnabled(is_photo)

    def _group_photo_paths(self) -> list[str]:
        """Пути фото текущей группы в порядке сетки."""
        paths: list[str] = []
        for row in range(self._grid_model.rowCount()):
            index = self._grid_model.index(row, 0)
            if self._grid_model.data(index, PhotoListModel.RowKindRole) != ROW_PHOTO:
                continue
            p = self._grid_model.data(index, PhotoListModel.PathRole)
            if p:
                paths.append(p)
        return paths

    def _update_pair_navigation(self):
        """Доступность стрелок «предыдущая/следующая пара» по позиции в дереве."""
        tree = self._active_groups_tree()
        item = tree.currentItem()
        row = tree.indexFromItem(item).row() if item is not None else -1
        count = tree.topLevelItemCount()
        self._viewer.set_pair_navigation(row > 0, 0 <= row < count - 1)

    def _open_grid_photo(self, path: str):
        """Открыть указанное фото группы в просмотрщике дубликатов."""
        if not path:
            return
        self._selected_path = path
        paths = self._group_photo_paths()
        if path not in paths:
            paths = [path]
        reference = self._reference_of(paths, self._tabs.currentIndex() == 1)
        similarity = self._pair_pct(reference, path)
        self._viewer.show_photos(paths, paths.index(path), reference, similarity)
        self._stack.setCurrentIndex(1)
        self._update_pair_navigation()
        self._header_layout.setContentsMargins(0, 0, 0, 0)
        for i in range(self._header_layout.count()):
            item = self._header_layout.itemAt(i)
            if item.widget():
                item.widget().hide()
        self._viewer.setFocus()

    def _on_grid_open(self):
        """Двойной клик по карточке: просмотр фото группы."""
        index = self._grid.currentIndex()
        if not index.isValid():
            return
        path = self._grid_model.data(index, PhotoListModel.PathRole)
        if path:
            self._open_grid_photo(path)

    def _open_group_row(self, row: int) -> bool:
        """Открыть пару из строки дерева; True, если переход состоялся."""
        tree = self._active_groups_tree()
        if not (0 <= row < tree.topLevelItemCount()):
            return False
        tree.setCurrentItem(tree.topLevelItem(row))
        paths = self._group_photo_paths()
        if len(paths) < 2:
            return False
        similar = self._tabs.currentIndex() == 1
        reference = self._reference_of(paths, similar)
        current = paths[1] if paths[0] == reference and len(paths) > 1 else paths[0]
        similarity = self._pair_pct(reference, current)
        self._viewer.show_photos(paths, max(0, paths.index(current)), reference, similarity)
        self._update_pair_navigation()
        return True

    def _open_adjacent_group(self, delta: int):
        """Перейти к следующей/предыдущей паре дубликатов прямо из просмотра."""
        tree = self._active_groups_tree()
        item = tree.currentItem()
        row = tree.indexFromItem(item).row() if item is not None else -1
        self._open_group_row(row + delta)

    def _close_viewer(self):
        self._stack.setCurrentIndex(0)
        for i in range(self._header_layout.count()):
            item = self._header_layout.itemAt(i)
            if item.widget():
                item.widget().show()
        self._header_layout.setContentsMargins(0, 0, 0, 0)
        self._grid.setFocus()

    def _show_current_in_folder(self):
        """Кнопка «Показать в папке»: выделить текущее фото в проводнике."""
        index = self._grid.currentIndex()
        if not index.isValid():
            return
        path = self._grid_model.data(index, PhotoListModel.PathRole)
        if path:
            self._selected_path = path
            self._show_in_folder()

    def _on_group_context_menu(self, tree, pos):
        item = tree.itemAt(pos)
        if item is None:
            return
        paths = item.data(0, _ROLE_PATH)
        if not paths:
            return
        first = paths[0] if isinstance(paths, (tuple, list)) else paths
        folder = os.path.dirname(os.path.normpath(first))
        
        menu = ContextMenuFactory.create_duplicates_group_menu(
            self,
            folder_path=folder,
            on_open_in_explorer=lambda: _open_in_explorer(folder),
            on_show_in_library=lambda: self._show_in_library(folder),
        )
        _safe_exec(menu, tree.viewport().mapToGlobal(pos))

    def _show_in_library(self, folder: str):
        """Переход к папке в основной библиотеке."""
        if folder:
            self.folderRequested.emit(folder)
        else:
            self.backRequested.emit()

    def _on_grid_context_menu(self, pos):
        # Ensure selection on right-click
        ensure_selection_on_right_click(
            self._grid,
            pos,
            self._grid.indexAt,
            self._grid.selectionModel(),
        )
        
        index = self._grid.indexAt(pos)
        if not index.isValid() or self._grid_model.kindAt(index.row()) != ROW_PHOTO:
            return
        
        path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not path:
            return
        self._selected_path = path

        menu = ContextMenuFactory.create_duplicates_grid_menu(
            self,
            file_path=path,
            on_open=lambda p=path: self._open_grid_photo(p),
            on_show_in_explorer=lambda: _open_in_explorer(path),
            on_compare=self._open_compare_dialog,
            on_tags=lambda: self._open_tags_dialog(path),
            on_move=self._move_selected_to_folder,
            on_delete=lambda: self._delete_checked(),
            on_rating=lambda stars: self._rate_path(stars, path),
        )
        _safe_exec(menu, self._grid.viewport().mapToGlobal(pos))

    def _rate_path(self, stars: int, path: str | None = None):
        if path is None:
            index = self._grid.currentIndex()
            if not index.isValid():
                return
            path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not path:
            return
        self.catalog.set_rating(path, stars)
        self._rebuild_feed()
        self._update_views()

    def _open_tags_dialog(self, path: str):
        """Open tags dialog for a specific file."""
        dlg = TagsDialog(self.catalog, [path], self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            self._rebuild_feed()

    def _open_compare_dialog(self):
        index = self._grid.currentIndex()
        if not index.isValid():
            return
        selected_path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not selected_path:
            return

        tree = self._active_groups_tree()
        item = tree.currentItem()
        paths = list(item.data(0, _ROLE_PATH)) if item is not None else []
        if not paths:
            return

        ref_path = self._reference_of(paths)
        similarity = self._pair_pct(ref_path, selected_path) if self._tabs.currentIndex() == 1 else None

        inliers = None
        dlg = ImageCompareDialog(
            ref_path, selected_path, None, self, inliers=inliers, similarity=similarity
        )
        dlg.exec()

    def _thumb_cache_allowed(self, path: str) -> bool:
        from app.imaging import is_video

        key = "cache/video" if is_video(path) else "cache/images"
        return as_bool(settings().value(key, True), True)

    def _on_grid_thumb_ready(self, path: str, thumb_path: str, width: int = 0,
                             height: int = 0, exif_dt: str = ""):
        self._grid_model.setThumb(path, thumb_path, width, height, exif_dt)
        if thumb_path and not self._thumb_cache_allowed(path):
            try:
                os.remove(thumb_path)
            except OSError:
                logger.debug("could not remove uncached thumb %s", thumb_path, exc_info=True)

    def _on_thumb_requested(self, path: str, existing: str, size: int):
        info = self._info.get(path, {})
        mtime = info.get("mtime", 0)
        from app.imaging import is_video

        cache_allowed = self._thumb_cache_allowed(path)
        preview_pct = None
        if is_video(path):
            # процент кадра видео берём из настроек (общий для всего приложения)
            preview_pct = max(0, min(100, as_int(settings().value("video/preview_pct", 10), 10)))
        dest = thumb_dest_for(self.thumbs_dir, path, mtime, size, preview_pct=preview_pct)
        if cache_allowed and existing == dest and os.path.exists(dest):
            self._grid_model.setThumb(path, dest, 0, 0, "")
            return
        if cache_allowed and existing and existing != dest and os.path.exists(existing):
            pm = QPixmap(existing)
            if not pm.isNull() and max(pm.width(), pm.height()) >= size:
                self._grid_model.setThumb(path, existing, 0, 0, "")
                return
        # пул, а не поток на каждую миниатюру: группа из тысяч фото не должна
        # порождать тысячи потоков
        self._thumb_pool.submit(self._gen_thumb, path, mtime, dest, size, preview_pct)

    def _gen_thumb(self, path: str, mtime: int, dest: str, size: int, preview_pct=None):
        width = height = 0
        exif_dt: str | None = ""
        ok = False
        try:
            if not os.path.exists(dest):
                os.makedirs(self.thumbs_dir, exist_ok=True)
                from app.imaging import is_video

                if is_video(path) and preview_pct is not None:
                    from app.workers import Worker

                    width, height, _duration = Worker._video_thumb(path, dest, size, preview_pct)
                    exif_dt = ""
                else:
                    width, height, exif_dt = process_image(path, dest, size)
            ok = os.path.exists(dest)
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            ok = False
        self._thumbReady.emit(path, dest if ok else "", width, height, exif_dt or "")

    def _mark_all_in_group(self):
        tree = self._active_groups_tree()
        item = tree.currentItem()
        if item is None:
            return
        paths = list(item.data(0, _ROLE_PATH))
        ref = self._reference_of(paths)
        # эталон не отмечаем: удалить сразу все копии почти никогда не нужно.
        # Кнопка задаёт отметку всей группы, а не добавляет к прежним:
        # иначе ранее отмеченный эталон оставался бы выбранным.
        self._checked.clear()
        self._checked.update(p for p in paths if p in self._info and p != ref)
        self._sync_grid_selection()
        self._update_delete_btn()

    def _unmark_all(self):
        self._checked.clear()
        self._sync_grid_selection()
        self._update_delete_btn()

    def _update_delete_btn(self):
        n = len(self._checked)
        self._del_btn.setText(t("to_trash_button_fmt", "В Корзину ({count})").format(count=n))
        self._del_btn.setEnabled(n > 0 and not self.searching)

    def _current_group_paths(self) -> set[str]:
        item = self._active_groups_tree().currentItem()
        return set(item.data(0, _ROLE_PATH)) if item is not None else set()

    def _show_in_folder(self):
        if self._selected_path:
            if os.name == "nt":
                subprocess.Popen(
                    ["explorer.exe", "/select,", os.path.normpath(self._selected_path)],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(os.path.normpath(self._selected_path))])

    @staticmethod
    def _show_folder_in_explorer(path: str):
        if os.name == "nt":
            subprocess.Popen(
                ["explorer.exe", os.path.normpath(path)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            subprocess.Popen(["xdg-open", os.path.normpath(path)])