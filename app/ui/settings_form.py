"""Общие UI-фабрики для диалога настроек.

Вынесены из settings_dialog.py: выравнивание полей, секции и компактные
кнопки. Никакого состояния главного окна здесь нет — только виджеты.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app import theme
from app.config import as_bool
from app.i18n import t
from app.views.file_types import ALL_FILE_EXTS, FILE_TYPE_GROUPS
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import LineEdit, PushButton

LABEL_W = 196
CONTROL_W = 140


class FormHelpers:
    """Простые фабрики с палитрой текущей темы."""

    def __init__(self):
        pal = theme.current()
        self._pal = pal

    def section_title(self, parent, text: str) -> None:
        label = QLabel(f"<b>{text}</b>")
        label.setStyleSheet(f"color: {self._pal['accent']}; padding-top: 2px;")
        parent.addWidget(label)

    def separator(self, parent) -> None:
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"background: {self._pal['border']}; border: none;")
        line.setFixedHeight(1)
        parent.addWidget(line)

    @staticmethod
    def form_layout() -> QFormLayout:
        form = QFormLayout()
        form.setContentsMargins(12, 0, 0, 0)
        form.setSpacing(7)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint
        )
        return form

    @staticmethod
    def form_row(form: QFormLayout, text: str, widget, width: int | None = CONTROL_W) -> None:
        label = QLabel(text)
        label.setFixedWidth(LABEL_W)
        if width:
            widget.setFixedWidth(width)
        form.addRow(label, widget)

    @staticmethod
    def compact_button(text: str, tooltip: str = "") -> PushButton:
        btn = PushButton(text)
        btn.setFixedHeight(32)
        if tooltip:
            btn.setToolTip(tooltip)
        return btn




@dataclass
class CardOverlayControls:
    box: QFrame
    show_rating_cb: QCheckBox
    show_tag_cb: QCheckBox
    mode_checks: dict[str, QCheckBox] = field(default_factory=dict)
    size_combo: QComboBox | None = None


def build_card_overlay_box(host, form: FormHelpers) -> CardOverlayControls:
    """Блок «Метки на карточках» вкладки «Вид»."""
    overlay_box = QFrame()
    overlay_box.setObjectName("cardOverlayBox")
    overlay_box.setFrameShape(QFrame.Shape.StyledPanel)
    overlay_l = QFormLayout(overlay_box)
    overlay_l.setContentsMargins(12, 10, 12, 10)
    overlay_l.setSpacing(6)
    overlay_l.setLabelAlignment(
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    )
    form.section_title(overlay_l, t("card_overlays", "Метки на карточках"))

    overlay_row = QHBoxLayout()
    show_rating_cb = QCheckBox(t("show_rating_badges", "Показывать оценку"))
    show_tag_cb = QCheckBox(t("show_tag_chips", "Показывать теги"))
    show_rating_cb.setChecked(as_bool(host.settings.value("view/show_rating_badges", True), True))
    show_tag_cb.setChecked(as_bool(host.settings.value("view/show_tag_chips", True), True))
    overlay_row.addWidget(show_rating_cb)
    overlay_row.addWidget(show_tag_cb)
    overlay_row.addStretch(1)
    overlay_l.addRow(t("card_overlays", "Метки на карточках:"), overlay_row)

    modes = set(host.model.overlay_modes)
    modes_row = QHBoxLayout()
    modes_row.setSpacing(14)
    mode_checks: dict[str, QCheckBox] = {}
    mode_labels = (
        ("list", t("overlay_list", "Список папок")),
        ("tree", t("overlay_tree", "Дерево папок")),
        ("tag", t("overlay_tag", "Теги")),
        ("rating", t("overlay_rating", "Оценённые")),
    )
    for key, label in mode_labels:
        cb = QCheckBox(label)
        cb.setObjectName(f"cardOverlayMode_{key}")
        cb.setChecked(key in modes)
        cb.setToolTip(t("card_overlay_mode_tip", "Показывать метки карточек в этом режиме"))
        mode_checks[key] = cb
        modes_row.addWidget(cb)
    modes_row.addStretch(1)
    overlay_l.addRow(t("card_overlay_modes", "Показывать метки в:"), modes_row)

    overlay_size_combo = QComboBox()
    overlay_size_combo.setObjectName("cardOverlaySizeCombo")
    overlay_size_combo.addItem(t("overlay_size_large", "Большие (как сейчас)"), "large")
    overlay_size_combo.addItem(t("overlay_size_medium", "Средние"), "medium")
    osize = str(host.settings.value("view/card_overlay_size", "large"))
    overlay_size_combo.setCurrentIndex(max(0, overlay_size_combo.findData(osize)))
    overlay_l.addRow(t("card_overlay_size", "Размер меток:"), overlay_size_combo)

    return CardOverlayControls(
        box=overlay_box,
        show_rating_cb=show_rating_cb,
        show_tag_cb=show_tag_cb,
        mode_checks=mode_checks,
        size_combo=overlay_size_combo,
    )


def build_file_types_tab(host) -> QWidget:
    """Вкладка «Типы файлов»: локальная копия настроек до нажатия ОК."""
    tab_ft = QWidget()
    ft_layout = QVBoxLayout(tab_ft)
    ft_layout.setContentsMargins(0, 0, 0, 0)
    ft_layout.setSpacing(0)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    ft_layout.addWidget(scroll)

    scroll_content = QWidget()
    scroll_content_layout = QVBoxLayout(scroll_content)
    scroll_content_layout.setContentsMargins(12, 12, 12, 12)
    scroll_content_layout.setSpacing(12)

    info = QLabel(t("files_info", "Отметьте типы файлов, которые нужно показывать в библиотеке."))
    info.setWordWrap(True)
    info.setStyleSheet(f"color: {theme.current()['muted']};")
    scroll_content_layout.addWidget(info)

    # Локальная копия настроек (транзакционность: применяется только при OK)
    raw = host.settings.value("file_types/enabled", "")
    if not raw:
        host._ft_enabled_temp = set(ALL_FILE_EXTS)
    else:
        host._ft_enabled_temp = set(x.strip().lower() for x in str(raw).split(",") if x.strip())

    host._ft_checks = {}
    host._ft_checks_by_group = {}
    host._ft_group_buttons = {}

    columns = QHBoxLayout()
    columns.setSpacing(8)
    for title, exts in FILE_TYPE_GROUPS.items():
        col = QVBoxLayout()
        col.setSpacing(4)
        header = QLabel(title)
        header.setStyleSheet("font-weight: bold;")
        col.addWidget(header)
        group_checks = []
        for ext in exts:
            cb = QCheckBox(ext)
            cb.setChecked(ext in host._ft_enabled_temp)
            cb.stateChanged.connect(host._ft_apply_enabled_temp)
            host._ft_checks[ext] = cb
            group_checks.append(cb)
            col.addWidget(cb)
        host._ft_checks_by_group[title] = group_checks

        btn = PushButton(t("select_all", "Выделить всё"))
        btn.setFixedHeight(24)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        btn.clicked.connect(lambda _=False, checks=group_checks, b=btn: host._ft_on_toggle_group(checks, b))
        host._ft_group_buttons[title] = btn
        for cb in group_checks:
            cb.stateChanged.connect(lambda _=0, checks=group_checks, b=btn: host._ft_update_toggle_text(checks, b))
        col.addStretch(1)
        col.addWidget(btn)

        w = QWidget()
        w.setLayout(col)
        columns.addWidget(w, 1)
    scroll_content_layout.addLayout(columns, 1)

    scroll.setWidget(scroll_content)
    return tab_ft


@dataclass
class GeneralControls:
    box: QWidget
    lang_combo: QComboBox
    close_combo: QComboBox


def build_general_tab(host) -> GeneralControls:
    """Вкладка «Общие»: язык и папка данных."""
    from app.i18n import LANGUAGES

    tab_general = QWidget()
    form_g = QFormLayout(tab_general)

    lang_combo = QComboBox()
    for code, name in LANGUAGES.items():
        lang_combo.addItem(name, code)
    current_lang = str(host.settings.value("ui/language", "ru"))
    idx = list(LANGUAGES.keys()).index(current_lang) if current_lang in LANGUAGES else 0
    lang_combo.setCurrentIndex(idx)
    form_g.addRow(t("language", "Язык:"), lang_combo)

    # Data directory with validation
    data_dir_row = QHBoxLayout()
    # Show actual default path if not set
    default_data_dir = str(Path.home() / ".photodesk")
    current_data_dir = str(host.settings.value("data_dir", ""))
    display_data_dir = current_data_dir if current_data_dir else default_data_dir
    host._data_dir_edit = LineEdit()
    host._data_dir_edit.setText(display_data_dir)
    host._data_dir_edit.setToolTip(t("data_dir_tip", "Папка для хранения базы данных и кэша миниатюр"))
    host._data_dir_edit.textChanged.connect(host._validate_data_dir)
    data_dir_btn = PushButton(t("browse", "Обзор…"))

    def _browse():
        start_dir = host._data_dir_edit.text() or str(Path.home())
        d = QFileDialog.getExistingDirectory(host, t("data_dir_msg", "Папка данных"), start_dir)
        if d:
            host._data_dir_edit.setText(d)

    data_dir_btn.clicked.connect(_browse)
    data_dir_row.addWidget(host._data_dir_edit, 1)
    data_dir_row.addWidget(data_dir_btn)
    form_g.addRow(t("data_dir", "Папка данных:"), data_dir_row)

    FormHelpers().section_title(form_g, t("behavior", "Поведение"))
    close_combo = QComboBox()
    close_combo.setObjectName("closeActionCombo")
    for value, label in (
        ("ask", t("close_ask", "Спрашивать при первом закрытии")),
        ("tray", t("close_tray", "Свернуть в трей")),
        ("quit", t("close_quit", "Выйти из программы")),
    ):
        close_combo.addItem(label, value)
    close_idx = close_combo.findData(str(host.settings.value("ui/close_action", "ask")))
    close_combo.setCurrentIndex(max(0, close_idx))
    form_g.addRow(t("close_action", "При закрытии окна:"), close_combo)

    # Store reference to OK button for enabling/disabling
    host._settings_ok_btn = None
    return GeneralControls(box=tab_general, lang_combo=lang_combo, close_combo=close_combo)


@dataclass
class ViewControls:
    box: QWidget
    theme_combo: QComboBox
    startup_combo: QComboBox
    thumb_combo: QComboBox
    sort_combo: QComboBox
    folder_sort_combo: QComboBox
    folder_order_combo: QComboBox
    file_order_combo: QComboBox
    overlay: CardOverlayControls


def build_view_tab(host, form: FormHelpers) -> ViewControls:
    """Вкладка «Вид»: тема, Sort/Order, стартовая страница и метки карточек."""
    tab_view = QWidget()
    form_v = QFormLayout(tab_view)

    theme_combo = QComboBox()
    theme_combo.addItems([t("theme_dark", "Тёмная"), t("theme_light", "Светлая")])
    theme_combo.setCurrentIndex(0 if str(host.settings.value("theme", "dark")) == "dark" else 1)
    form_v.addRow(t("theme", "Тема:"), theme_combo)

    startup_combo = QComboBox()
    startup_combo.setObjectName("startupPageCombo")
    startup_combo.addItem(t("startup_start", "Стартовая страница"), "start")
    startup_combo.addItem(t("startup_last", "Последняя открытая папка"), "last_folder")
    startup_idx = startup_combo.findData(str(host.settings.value("view/startup_page", "start")))
    startup_combo.setCurrentIndex(max(0, startup_idx))
    form_v.addRow(t("startup", "Стартовая страница:"), startup_combo)

    thumb_combo = QComboBox()
    thumb_combo.addItems([t("small", "Маленькие"), t("medium", "Средние"), t("large", "Большие"), t("huge", "Огромные")])
    ts = str(host.settings.value("thumb_size", "medium"))
    thumb_combo.setCurrentIndex({"small": 0, "medium": 1, "large": 2, "huge": 3}.get(ts, 1))
    form_v.addRow(t("thumb_size", "Размер эскизов:"), thumb_combo)

    sort_combo = QComboBox()
    sort_combo.addItems([t("by_name", "По имени"), t("by_date", "По дате"), t("by_size", "По размеру")])
    srt = str(host.settings.value("sort", "name"))
    sort_combo.setCurrentIndex({"name": 0, "date": 1, "size": 2}.get(srt, 0))
    form_v.addRow(t("sort_photos", "Сортировка фото:"), sort_combo)

    # Folder sorting options: ключ и направление — отдельными списками,
    # как в меню «Вид → Папки» (иначе выбор «По количеству/размеру» терялся
    # при нажатии «ОК», а «Порядок для папок» игнорировался).
    folder_sort_combo = QComboBox()
    folder_sort_combo.addItems([t("by_name", "По имени"), t("by_count", "По количеству"), t("by_size", "По размеру"), t("by_date", "По дате")])
    fs = str(host.settings.value("folder_sort", "name"))
    folder_sort_combo.setCurrentIndex(
        {"name": 0, "count": 1, "size": 2, "date": 3}.get(fs, 0)
    )
    form_v.addRow(t("sort_folders", "Сортировка папок:"), folder_sort_combo)

    # Sort order for folders
    folder_order_combo = QComboBox()
    folder_order_combo.addItems([t("ascending", "По возрастанию"), t("descending", "По убыванию")])
    folder_order_combo.setCurrentIndex(1 if host._folder_sort_desc else 0)
    form_v.addRow(t("folder_order", "Порядок для папок:"), folder_order_combo)

    # Sort order for files
    file_order_combo = QComboBox()
    file_order_combo.addItems([t("ascending", "По возрастанию"), t("descending", "По убыванию")])
    file_order_combo.setCurrentIndex(1 if host._sort_desc else 0)
    form_v.addRow(t("file_order", "Порядок для файлов:"), file_order_combo)
    overlay = build_card_overlay_box(host, form)
    form_v.addRow(overlay.box)
    return ViewControls(
        box=tab_view,
        theme_combo=theme_combo,
        startup_combo=startup_combo,
        thumb_combo=thumb_combo,
        sort_combo=sort_combo,
        folder_sort_combo=folder_sort_combo,
        folder_order_combo=folder_order_combo,
        file_order_combo=file_order_combo,
        overlay=overlay,
    )
