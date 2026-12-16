"""Builder for the duplicates page UI (layout only, no search logic)."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QRadioButton,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from app import theme
from app.features import CV2_ERROR, HAVE_CV2
from app.hashing import SIMILAR_MAX_THRESHOLD, similarity_pct
from app.i18n import t
from app.models import PhotoListModel
from app.views.photo_grid import PhotoGridView


def build_duplicates_ui(host, *, GroupsTree, SampleDropWidget, InlineViewer) -> None:
    root = QVBoxLayout(host)
    root.setContentsMargins(16, 16, 16, 16)
    root.setSpacing(10)
    muted = f"color: {theme.current()['muted']};"

    header = QHBoxLayout()
    header.setSpacing(8)
    host._back_btn = QToolButton()
    host._back_btn.setText(t('ui_0e688a0be117', "← Назад в библиотеку"))
    host._back_btn.setToolTip(t('ui_297dd7e2a055', "Вернуться к основному просмотрщику библиотеки"))
    host._back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    host._back_btn.clicked.connect(host.backRequested.emit)
    header.addWidget(host._back_btn, 0, Qt.AlignmentFlag.AlignVCenter)
    header.addStretch(1)
    host._header_layout = header  # сохраняем ссылку для скрытия/показа
    root.addLayout(header)

    # Прогресс, фаза и управление живут в «Очереди задач» главного окна.
    # Локальную полосу и подпись фазы здесь не дублируем: в рабочей
    # области — одно спокойное сообщение о выполняющемся поиске.
    list_page = QWidget()
    list_l = QVBoxLayout(list_page)
    list_l.setContentsMargins(0, 0, 0, 0)
    list_l.setSpacing(root.spacing())

    splitter = QSplitter(Qt.Orientation.Horizontal)

    left = QWidget()
    left.setMinimumWidth(280)
    left.setMaximumWidth(420)
    left_l = QVBoxLayout(left)
    left_l.setContentsMargins(0, 0, 0, 0)
    left_l.setSpacing(8)

    host._tabs = QTabWidget()

    def make_group_tab(hint: str, accept_photos: bool = False):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(6)
        # «Похожие» принимают дроп карточек из ленты (перегруппировка);
        # точные группы — файловое тождество, перетаскивание бессмысленно
        tree_cls = GroupsTree if accept_photos else QTreeWidget
        tree = tree_cls()
        tree.setHeaderLabels([t("folder_header", "Папка"), t("files_count_header", "Файлов"), t("similarity_header", "Похожесть")])
        tree.setAlternatingRowColors(True)
        tree.setRootIsDecorated(False)
        tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        tree.setToolTip(hint)
        tree.setSortingEnabled(True)
        tree.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        h = tree.header()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        empty = QLabel("")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setWordWrap(True)
        empty.setStyleSheet(muted)
        lay.addWidget(tree, 1)
        lay.addWidget(empty, 1)
        tree.setVisible(False)
        return page, tree, empty

    page_e, host._groups_exact, host._empty_exact = make_group_tab(
        "Файлы с полностью одинаковым содержимым (SHA-256)."
    )
    host._tabs.addTab(page_e, t("dup_exact", "Точные"))
    page_s, host._groups_similar, host._empty_similar = make_group_tab(
        "Визуально похожие кадры с поддержкой поворотов (0°, 90°, 180°, 270°).",
        accept_photos=True,
    )
    host._tabs.addTab(page_s, t("dup_similar", "Похожие"))
    left_l.addWidget(host._tabs, 1)

    host._sample_drop = SampleDropWidget()
    left_l.addWidget(host._sample_drop)

    scope_box = QVBoxLayout()
    scope_box.setSpacing(2)
    scope_box.addWidget(QLabel(t('ui_fe655097b3c4', "Область:")))
    host._rb_library = QRadioButton(t('ui_9b1f64a4059c', "Вся библиотека"))
    host._rb_library.setChecked(host.current_folder is None)
    scope_box.addWidget(host._rb_library)
    host._rb_current = QRadioButton(
        f"{t("folder_header", "Папка")}: {host.current_folder}" if host.current_folder else t("folder_not_open", "Папка: не открыта")
    )
    host._rb_current.setEnabled(bool(host.current_folder))
    # восстанавливаем область, выбранную в прошлый раз: иначе после
    # перезапуска искали бы по всей библиотеке и не находили кэш папки
    try:
        from app.config import settings as _settings

        _saved_scope = str(_settings().value("duplicates/scope", "library"))
    except Exception:
        _saved_scope = "library"
    if _saved_scope == "folder" and host.current_folder:
        host._rb_current.setChecked(True)
    else:
        host._rb_library.setChecked(True)
    scope_box.addWidget(host._rb_current)
    left_l.addLayout(scope_box)

    thr_row = QHBoxLayout()
    thr_row.setSpacing(6)
    thr_row.addWidget(QLabel(t('ui_e63a6224ae59', "Похожести от:")))
    host._thr_slider = QSlider(Qt.Orientation.Horizontal)
    host._thr_slider.setRange(0, SIMILAR_MAX_THRESHOLD)
    host._thr_slider.setValue(host._threshold)
    # значение слайдера — допустимое расстояние в битах (больше бит = ниже
    # похожесть). Разворачиваем слайдер: влево — процент меньше (мягче),
    # вправо — больше (строже). invertedControls — чтобы то же происходило
    # со стрелками клавиатуры и колесом мыши.
    host._thr_slider.setInvertedAppearance(True)
    host._thr_slider.setInvertedControls(True)
    host._thr_slider.setToolTip(
        t('ui_d45344637dc3', "Влево — меньше сходство (больше результатов), вправо — строже")
    )
    host._thr_val = QLabel(f"{similarity_pct(host._threshold):.0f} %")
    host._thr_val.setMinimumWidth(44)
    thr_row.addWidget(host._thr_slider, 1)
    thr_row.addWidget(host._thr_val)
    left_l.addLayout(thr_row)

    host._hash_note_lbl = QLabel("")
    host._hash_note_lbl.setWordWrap(True)
    host._hash_note_lbl.setStyleSheet(muted + " font-size: 11px;")
    host._hash_note_lbl.setVisible(False)
    left_l.addWidget(host._hash_note_lbl)
    host._diag_lbl = QLabel("")
    host._diag_lbl.setWordWrap(True)
    host._diag_lbl.setStyleSheet(muted + " font-size: 11px;")
    host._diag_lbl.setVisible(False)
    left_l.addWidget(host._diag_lbl)
    if not HAVE_CV2:
        # показываем интерпретатор, которым запущено приложение: pip нужно
        # вызвать именно им, иначе библиотека встанет в другое окружение
        cv_hint = QLabel(
            t("opencv_missing", "OpenCV не найден")
            + (f" ({CV2_ERROR})" if CV2_ERROR else "")
            + ".\nУстановите командой:\n"
            + f'"{sys.executable}" -m pip install opencv-python-headless numpy'
            + "\nи перезапустите приложение."
        )
        cv_hint.setWordWrap(True)
        cv_hint.setStyleSheet(muted + " font-size: 11px;")
        cv_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        left_l.addWidget(cv_hint)

    ref_row = QHBoxLayout()
    ref_row.setSpacing(6)
    ref_row.addWidget(QLabel(t('ui_7237301eb2fd', "Эталон:")))
    host._ref_combo = QComboBox()
    host._ref_combo.addItem(t("ref_current_folder", "Из текущей папки"), "folder")
    host._ref_combo.addItem(t("ref_newer_date", "По более новой дате"), "date")
    ref_row.addWidget(host._ref_combo, 1)
    left_l.addLayout(ref_row)

    btn_box = QVBoxLayout()
    btn_box.setSpacing(6)
    host._btn_search = QPushButton(t('ui_ed6e1d0308c4', "Найти"))
    btn_box.addWidget(host._btn_search)
    host._mark_btn = QPushButton(t('ui_9e28cb4b321b', "Отметить всех в группе"))
    btn_box.addWidget(host._mark_btn)
    host._unmark_btn = QPushButton(t('ui_923a0e918387', "Снять все отметки"))
    btn_box.addWidget(host._unmark_btn)
    host._del_btn = QPushButton(t('ui_d13534512b55', "В Корзину (0)"))
    host._del_btn.setEnabled(False)
    btn_box.addWidget(host._del_btn)
    left_l.addLayout(btn_box)
    splitter.addWidget(left)

    right = QWidget()
    right_l = QVBoxLayout(right)
    right_l.setContentsMargins(0, 0, 0, 0)
    right_l.setSpacing(8)
    host._group_lbl = QLabel(t('ui_579666be632b', "Файлы выбранной группы"))
    right_l.addWidget(host._group_lbl)
    host._grid_model = PhotoListModel(host.thumbs_dir)
    host._grid = PhotoGridView()
    host._grid.setModel(host._grid_model)
    host._grid.setCardSize("medium")
    right_l.addWidget(host._grid, 1)
    host._members_empty = QLabel("")
    host._members_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
    host._members_empty.setWordWrap(True)
    host._members_empty.setStyleSheet(muted)
    right_l.addWidget(host._members_empty, 1)
    host._grid.setVisible(False)

    open_row = QHBoxLayout()
    open_row.setContentsMargins(12, 0, 0, 0)
    host._compare_btn = QPushButton(t('ui_50f98a1dbacf', "Сравнить с эталоном…"))
    host._compare_btn.setEnabled(False)
    open_row.addWidget(host._compare_btn)

    host._open_btn = QPushButton(t('ui_405006f3abe1', "Показать в папке"))
    host._open_btn.setEnabled(False)
    open_row.addWidget(host._open_btn)
    open_row.addStretch(1)
    right_l.addLayout(open_row)
    splitter.addWidget(right)
    splitter.setStretchFactor(0, 0)
    splitter.setStretchFactor(1, 1)
    splitter.setSizes([330, 640])
    list_l.addWidget(splitter, 1)
    host._stack = QStackedWidget()
    host._stack.addWidget(list_page)
    host._viewer = InlineViewer()
    host._viewer.closeRequested.connect(host._close_viewer)
    host._viewer.prevPairRequested.connect(lambda: host._open_adjacent_group(-1))
    host._viewer.nextPairRequested.connect(lambda: host._open_adjacent_group(1))
    host._viewer.deleteRequested.connect(host._delete_paths_from_viewer)
    from app.config import settings as get_settings
    view_mode = str(get_settings().value("duplicates/view_mode", "normal"))
    host._viewer.set_view_mode(view_mode if view_mode in ("normal", "compare") else "normal")
    host._stack.addWidget(host._viewer)
    root.addWidget(host._stack, 1)
