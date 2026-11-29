"""Диалог настроек PhotoDesk.

Вынесен из ``MainWindow`` на этапе 1 архитектурного рефакторинга.
Функция получает ``host`` (главное окно) и сохраняет все его атрибуты —
``_cache_info_label``, ``_db_info_label``, objectName контролов и порядок
применения настроек остаются прежними.
"""

from __future__ import annotations

from pathlib import Path

from app import scan_settings, theme
from app.config import as_bool, as_int
from app.duplicate_search import DEFAULT_KNN_K, DEFAULT_MAX_VERIFY_PAIRS
from app.thumbnail_cache import MAX_BUDGET_MB, MIN_BUDGET_MB
from app.views.file_types import ALL_FILE_EXTS, FILE_TYPE_GROUPS
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import LineEdit, PushButton


def open_settings(host) -> None:
    from app.i18n import LANGUAGES

    dlg = QDialog(host)
    dlg.setWindowTitle("Настройки")
    dlg.resize(560, 480)

    def start_operation(operation, param=None, title=""):
        # диалог настроек модальный: закрываем его перед долгой операцией,
        # иначе главное окно остаётся заблокированным на весь скан
        dlg.accept()
        host._run_with_progress(operation, param, title)

    layout = QVBoxLayout(dlg)
    tabs = QTabWidget()

    # Единая сетка для вкладок «База данных» и «Кэш»: подпись слева,
    # контрол фиксированной ширины справа. Раньше ширина подписей задавалась
    # вручную (100/140/180/200) и поля стояли «лесенкой».
    pal = theme.current()
    LABEL_W = 196
    CONTROL_W = 140

    def section_title(parent, text):
        label = QLabel(f"<b>{text}</b>")
        label.setStyleSheet(f"color: {pal['accent']}; padding-top: 2px;")
        parent.addWidget(label)

    def separator(parent):
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"background: {pal['border']}; border: none;")
        line.setFixedHeight(1)
        parent.addWidget(line)

    def form_layout():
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

    def form_row(form, text, widget, width=CONTROL_W):
        label = QLabel(text)
        label.setFixedWidth(LABEL_W)
        if width:
            widget.setFixedWidth(width)
        form.addRow(label, widget)

    def compact_button(text, tooltip=""):
        btn = PushButton(text)
        btn.setFixedHeight(32)
        if tooltip:
            btn.setToolTip(tooltip)
        return btn

    # --- Общие ---
    tab_general = QWidget()
    form_g = QFormLayout(tab_general)

    lang_combo = QComboBox()
    for code, name in LANGUAGES.items():
        lang_combo.addItem(name, code)
    current_lang = str(host.settings.value("ui/language", "ru"))
    idx = list(LANGUAGES.keys()).index(current_lang) if current_lang in LANGUAGES else 0
    lang_combo.setCurrentIndex(idx)
    form_g.addRow("Язык:", lang_combo)

    # Data directory with validation
    data_dir_row = QHBoxLayout()
    # Show actual default path if not set
    default_data_dir = str(Path.home() / ".photodesk")
    current_data_dir = str(host.settings.value("data_dir", ""))
    display_data_dir = current_data_dir if current_data_dir else default_data_dir
    host._data_dir_edit = LineEdit()
    host._data_dir_edit.setText(display_data_dir)
    host._data_dir_edit.setToolTip("Папка для хранения базы данных и кэша миниатюр")
    host._data_dir_edit.textChanged.connect(host._validate_data_dir)
    data_dir_btn = PushButton("Обзор…")

    def _browse():
        start_dir = host._data_dir_edit.text() or str(Path.home())
        d = QFileDialog.getExistingDirectory(host, "Папка данных", start_dir)
        if d:
            host._data_dir_edit.setText(d)

    data_dir_btn.clicked.connect(_browse)
    data_dir_row.addWidget(host._data_dir_edit, 1)
    data_dir_row.addWidget(data_dir_btn)
    form_g.addRow("Папка данных:", data_dir_row)

    # Store reference to OK button for enabling/disabling
    host._settings_ok_btn = None

    tabs.addTab(tab_general, "Общие")

    # --- Вид ---
    tab_view = QWidget()
    form_v = QFormLayout(tab_view)

    theme_combo = QComboBox()
    theme_combo.addItems(["Тёмная", "Светлая"])
    theme_combo.setCurrentIndex(0 if str(host.settings.value("theme", "dark")) == "dark" else 1)
    form_v.addRow("Тема:", theme_combo)

    startup_combo = QComboBox()
    startup_combo.setObjectName("startupPageCombo")
    startup_combo.addItem("Стартовая страница", "start")
    startup_combo.addItem("Последняя открытая папка", "last_folder")
    startup_idx = startup_combo.findData(str(host.settings.value("view/startup_page", "start")))
    startup_combo.setCurrentIndex(max(0, startup_idx))
    form_v.addRow("Стартовая страница:", startup_combo)

    thumb_combo = QComboBox()
    thumb_combo.addItems(["Маленькие", "Средние", "Большие", "Огромные"])
    ts = str(host.settings.value("thumb_size", "medium"))
    thumb_combo.setCurrentIndex({"small": 0, "medium": 1, "large": 2, "huge": 3}.get(ts, 1))
    form_v.addRow("Размер эскизов:", thumb_combo)

    sort_combo = QComboBox()
    sort_combo.addItems(["По имени", "По дате", "По размеру"])
    srt = str(host.settings.value("sort", "name"))
    sort_combo.setCurrentIndex({"name": 0, "date": 1, "size": 2}.get(srt, 0))
    form_v.addRow("Сортировка фото:", sort_combo)

    # Folder sorting options: ключ и направление — отдельными списками,
    # как в меню «Вид → Папки» (иначе выбор «По количеству/размеру» терялся
    # при нажатии «ОК», а «Порядок для папок» игнорировался).
    folder_sort_combo = QComboBox()
    folder_sort_combo.addItems(["По имени", "По количеству", "По размеру", "По дате"])
    fs = str(host.settings.value("folder_sort", "name"))
    folder_sort_combo.setCurrentIndex(
        {"name": 0, "count": 1, "size": 2, "date": 3}.get(fs, 0)
    )
    form_v.addRow("Сортировка папок:", folder_sort_combo)

    # Sort order for folders
    folder_order_combo = QComboBox()
    folder_order_combo.addItems(["По возрастанию", "По убыванию"])
    folder_order_combo.setCurrentIndex(1 if host._folder_sort_desc else 0)
    form_v.addRow("Порядок для папок:", folder_order_combo)

    # Sort order for files
    file_order_combo = QComboBox()
    file_order_combo.addItems(["По возрастанию", "По убыванию"])
    file_order_combo.setCurrentIndex(1 if host._sort_desc else 0)
    form_v.addRow("Порядок для файлов:", file_order_combo)

    tabs.addTab(tab_view, "Вид")

    # --- Типы файлов ---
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

    info = QLabel("Отметьте типы файлов, которые нужно показывать в библиотеке.")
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

        btn = PushButton("Выделить всё")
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
    tabs.addTab(tab_ft, "Типы файлов")

    # --- База данных ---
    tab_db = QWidget()
    db_outer = QVBoxLayout(tab_db)
    db_outer.setContentsMargins(0, 0, 0, 0)
    db_scroll = QScrollArea()
    db_scroll.setWidgetResizable(True)
    db_scroll.setFrameShape(QFrame.Shape.NoFrame)
    db_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    db_outer.addWidget(db_scroll)
    db_content = QWidget()
    db_layout = QVBoxLayout(db_content)
    db_layout.setContentsMargins(12, 12, 12, 12)
    db_layout.setSpacing(10)

    # Метрики — отдельная informational полоса, а не строка в общей рамке.
    host._db_info_label = QLabel()
    host._db_info_label.setWordWrap(True)
    host._update_db_info_label()
    db_layout.addWidget(host._db_info_label)

    # --- Автообслуживание ---
    section_title(db_layout, "Автообслуживание")
    db_form = form_layout()
    cfg = scan_settings.load(host.settings)

    startup_cb = QCheckBox("Сканировать при запуске")
    startup_cb.setChecked(as_bool(cfg["scan/startup"], True))
    db_layout.addWidget(startup_cb)

    delay_spin = QSpinBox()
    delay_spin.setObjectName("scanDelaySpin")
    delay_spin.setRange(0, 3600)  # те же пределы, что в менеджере папок
    delay_spin.setValue(as_int(cfg["scan/startup_delay_s"], 15))
    form_row(db_form, "Задержка старта (с):", delay_spin)
    delay_spin.setEnabled(startup_cb.isChecked())
    startup_cb.toggled.connect(delay_spin.setEnabled)
    db_layout.addLayout(db_form)

    periodic_cb = QCheckBox("Периодическое сканирование")
    periodic_cb.setChecked(as_bool(cfg["scan/periodic"], True))
    db_layout.addWidget(periodic_cb)

    interval_form = form_layout()
    interval_spin = QSpinBox()
    interval_spin.setObjectName("scanIntervalSpin")
    interval_spin.setRange(1, 1440)  # те же пределы, что в менеджере папок
    interval_spin.setValue(as_int(cfg["scan/interval_min"], 10))
    form_row(interval_form, "Интервал (мин):", interval_spin)
    interval_spin.setEnabled(periodic_cb.isChecked())
    periodic_cb.toggled.connect(interval_spin.setEnabled)
    db_layout.addLayout(interval_form)

    auto_opt_cb = QCheckBox("Автоматически оптимизировать базу каждые")
    auto_opt_cb.setChecked(as_bool(host.settings.value("db/auto_optimize", False)))
    db_layout.addWidget(auto_opt_cb)
    auto_opt_form = form_layout()
    auto_opt_days = QSpinBox()
    auto_opt_days.setObjectName("autoOptDaysSpin")
    auto_opt_days.setRange(1, 90)
    auto_opt_days.setValue(as_int(host.settings.value("db/auto_optimize_days", 7), 7))
    auto_opt_days.setSuffix(" дней")
    auto_opt_days.setEnabled(auto_opt_cb.isChecked())
    auto_opt_cb.toggled.connect(auto_opt_days.setEnabled)
    form_row(auto_opt_form, "Период:", auto_opt_days)
    db_layout.addLayout(auto_opt_form)

    separator(db_layout)

    # --- Хеширование ---
    section_title(db_layout, "Хеширование")
    host._hash_chk = QCheckBox("Фоновое хеширование")
    host._hash_chk.setChecked(host._hash_enabled())
    db_layout.addWidget(host._hash_chk)
    host._hash_rebuild_new_cb = QCheckBox("Только новые или изменённые")
    host._hash_rebuild_new_cb.setObjectName("hashRebuildNewCb")
    host._hash_rebuild_new_cb.setChecked(as_bool(host.settings.value("hash/rebuild_only_new", True), True))
    # дочерняя опция — с лёгким отступом и неактивна без хеширования
    host._hash_rebuild_new_cb.setStyleSheet(f"margin-left: 20px; color: {pal['muted']};")
    host._hash_rebuild_new_cb.setEnabled(host._hash_chk.isChecked())
    host._hash_chk.toggled.connect(host._hash_rebuild_new_cb.setEnabled)
    db_layout.addWidget(host._hash_rebuild_new_cb)
    rehash_row = QHBoxLayout()
    rehash_btn = compact_button("Перехешировать всё")
    rehash_btn.clicked.connect(host._rehash_all)
    rehash_row.addWidget(rehash_btn)
    rehash_row.addStretch(1)
    db_layout.addLayout(rehash_row)

    separator(db_layout)

    # --- Поиск дубликатов: выбор ANN-бэкенда ---
    section_title(db_layout, "Поиск дубликатов")
    from app.vector_search import available_backends

    backend_names = {
        "hnsw": "HNSW (рекомендуется)",
        "faiss": "FAISS",
        "lsh": "LSH (без зависимостей)",
    }
    backend_combo = QComboBox()
    backend_combo.setObjectName("searchBackendCombo")
    saved_backend = str(host.settings.value("duplicates/search_backend", "hnsw"))
    for name in available_backends():
        backend_combo.addItem(backend_names.get(name, name), name)
    idx = backend_combo.findData(saved_backend)
    if idx >= 0:
        backend_combo.setCurrentIndex(idx)
    space_combo = QComboBox()
    space_combo.setObjectName("embeddingSpaceCombo")
    space_combo.addItem("OpenCV-дескриптор (по умолчанию)", "semantic")
    space_combo.addItem("DINOv2-small ONNX (384)", "dinov2_small")
    saved_space = str(host.settings.value("duplicates/embedding_space", "dinov2_small"))
    space_idx = space_combo.findData(saved_space)
    if space_idx >= 0:
        space_combo.setCurrentIndex(space_idx)
    view_mode_combo = QComboBox()
    view_mode_combo.setObjectName("dupViewModeCombo")
    view_mode_combo.addItem("Обычный просмотр", "normal")
    view_mode_combo.addItem("Сравнение с эталоном", "compare")
    saved_mode = str(host.settings.value("duplicates/view_mode", "normal"))
    mode_idx = view_mode_combo.findData(saved_mode)
    if mode_idx >= 0:
        view_mode_combo.setCurrentIndex(mode_idx)

    ann_form = form_layout()
    form_row(ann_form, "Алгоритм:", backend_combo)
    form_row(ann_form, "Признаки:", space_combo)

    search_thr_spin = QSpinBox()
    search_thr_spin.setObjectName("dupSearchThresholdSpin")
    search_thr_spin.setRange(50, 95)
    search_thr_spin.setSuffix(" %")
    search_thr_spin.setValue(as_int(host.settings.value("duplicates/search_threshold_pct", 70), 70))
    search_thr_spin.setToolTip("Порог при поиске; ползунок в результатах фильтрует по реальной оценке")
    form_row(ann_form, "Порог поиска:", search_thr_spin)
    form_row(ann_form, "Просмотр дубликатов:", view_mode_combo)

    knn_spin = QSpinBox()
    knn_spin.setObjectName("searchKnnSpin")
    knn_spin.setRange(4, 128)
    knn_spin.setValue(as_int(host.settings.value("duplicates/knn_k", DEFAULT_KNN_K), DEFAULT_KNN_K))
    form_row(ann_form, "Соседей:", knn_spin)

    verify_spin = QSpinBox()
    verify_spin.setObjectName("maxVerifyPairsSpin")
    verify_spin.setRange(0, 1_000_000)
    verify_spin.setSingleStep(10_000)
    verify_spin.setSpecialValueText("без ограничения")
    verify_spin.setValue(as_int(host.settings.value("duplicates/max_verify_pairs", DEFAULT_MAX_VERIFY_PAIRS), DEFAULT_MAX_VERIFY_PAIRS))
    form_row(ann_form, "Пар на проверку:", verify_spin)
    db_layout.addLayout(ann_form)

    separator(db_layout)

    # --- Нейро-поиск: DINOv2-small ONNX ---
    section_title(db_layout, "Нейро-поиск (DINOv2)")
    from app import onnx_embeddings as ml

    ml_enabled_cb = QCheckBox("Индексировать все фото через DINOv2")
    ml_enabled_cb.setObjectName("mlEnabledCb")
    ml_enabled_cb.setChecked(as_bool(host.settings.value("ml/enabled", True), True))
    db_layout.addWidget(ml_enabled_cb)
    ml_form = form_layout()
    ml_batch_spin = QSpinBox()
    ml_batch_spin.setObjectName("mlBatchSpin")
    ml_batch_spin.setRange(1, 64)
    ml_batch_spin.setValue(as_int(host.settings.value("ml/batch_size", 24), 24))
    form_row(ml_form, "Размер батча:", ml_batch_spin)
    ml_threads_spin = QSpinBox()
    ml_threads_spin.setObjectName("mlThreadsSpin")
    ml_threads_spin.setRange(1, 8)
    ml_threads_spin.setValue(as_int(host.settings.value("ml/threads", 4), 4))
    form_row(ml_form, "Потоки CPU:", ml_threads_spin)
    db_layout.addLayout(ml_form)
    rebuild_ml_btn = compact_button("Перестроить ML-индекс")
    rebuild_ml_btn.setToolTip(
        "Удалить все DINOv2-векторы и вычислить их заново (в фоне, несколько часов)"
    )
    rebuild_ml_btn.clicked.connect(host._rebuild_ml_index)
    rebuild_ml_btn.setEnabled(ml.is_available())
    db_layout.addWidget(rebuild_ml_btn)

    separator(db_layout)

    # --- Действия (тяжёлые и деструктивные) ---
    section_title(db_layout, "Действия")
    db_actions = QHBoxLayout()
    db_actions.setSpacing(8)
    b2 = compact_button("Обновить базу")
    b2.setToolTip("Полное сканирование всех отслеживаемых папок")
    b2.clicked.connect(lambda: start_operation("scan", True, "Обновление базы"))
    b3 = compact_button("Оптимизация базы…")
    b3.clicked.connect(lambda: start_operation("optimize", None, "Оптимизация базы данных"))
    db_actions.addWidget(b2)
    db_actions.addWidget(b3)
    db_actions.addStretch(1)
    db_layout.addLayout(db_actions)

    separator(db_layout)
    section_title(db_layout, "Дополнительно")
    b4 = compact_button("Сбросить результаты поиска дубликатов…")
    b4.setStyleSheet(f"color: {pal['muted']};")
    b4.setToolTip(
        "Удалить все сохранённые группы точных и похожих дубликатов из кэша "
        "базы данных. Поиск придётся запускать заново."
    )
    b4.clicked.connect(lambda: start_operation("reset_duplicates", None, "Сброс кэша дубликатов"))
    b4_row = QHBoxLayout()
    b4_row.addWidget(b4)
    b4_row.addStretch(1)
    db_layout.addLayout(b4_row)

    db_layout.addStretch(1)
    db_scroll.setWidget(db_content)
    tabs.addTab(tab_db, "База данных")

    # --- Кэш ---
    cache_scroll = QScrollArea()
    cache_scroll.setWidgetResizable(True)
    cache_scroll.setFrameShape(QFrame.Shape.NoFrame)
    cache_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    cache_content = QWidget()
    cache_layout = QVBoxLayout(cache_content)
    cache_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
    cache_layout.setContentsMargins(12, 12, 12, 12)
    cache_layout.setSpacing(10)

    # Информационная полоса вместо большой красной кнопки в центре внимания.
    status_bar = QFrame()
    status_bar.setObjectName("cacheStatus")
    status_bar.setStyleSheet(
        f"QFrame#cacheStatus {{ background: {pal['card_bg']}; "
        f"border: 1px solid {pal['border']}; border-radius: 6px; }}"
    )
    status_l = QHBoxLayout(status_bar)
    status_l.setContentsMargins(10, 6, 10, 6)
    status_l.setSpacing(10)
    host._cache_info_label = QLabel()
    host._cache_info_label.setWordWrap(True)
    host._cache_info_label.setStyleSheet(f"color: {pal['muted']}; font-size: 11px;")
    host._update_cache_info_label()
    status_l.addWidget(host._cache_info_label, 1)
    clear_cache_btn = compact_button("Очистить кэш")
    clear_cache_btn.setToolTip("Удалить все файлы кэша миниатюр")
    clear_cache_btn.clicked.connect(host._clear_cache)
    status_l.addWidget(clear_cache_btn)
    cache_layout.addWidget(status_bar)

    # Группа 1 — что кэшировать
    section_title(cache_layout, "Что кэшировать")
    cache_types_group = QWidget()
    cache_types_layout = QHBoxLayout(cache_types_group)
    cache_types_layout.setContentsMargins(12, 0, 0, 0)
    cache_types_layout.setSpacing(16)
    host._cache_video_cb = QCheckBox("Кэшировать превью видео")
    host._cache_video_cb.setChecked(as_bool(host.settings.value("cache/video", True), True))
    cache_types_layout.addWidget(host._cache_video_cb)
    # Migration: старый ключ cache/raw → cache/images
    cache_images_val = host.settings.value("cache/images")
    if cache_images_val is None:
        cache_images_val = host.settings.value("cache/raw", True)
    host._cache_images_cb = QCheckBox("Кэшировать превью изображений")
    host._cache_images_cb.setChecked(as_bool(cache_images_val, True))
    cache_types_layout.addWidget(host._cache_images_cb)
    cache_types_layout.addStretch(1)
    cache_layout.addWidget(cache_types_group)

    separator(cache_layout)

    # Группа 2 — область предзагрузки и лимиты
    section_title(cache_layout, "Область предзагрузки и лимиты")
    mode_group = QWidget()
    mode_layout = QVBoxLayout(mode_group)
    mode_layout.setContentsMargins(12, 0, 0, 0)
    mode_layout.setSpacing(6)
    host._cache_rb_current = QRadioButton("Только текущая папка")
    host._cache_rb_custom = QRadioButton("Заданное количество")
    current_mode = str(host.settings.value("thumbs/cache_mode", "custom"))
    if current_mode not in ("current", "custom"):
        current_mode = "custom"
    (host._cache_rb_current if current_mode == "current" else host._cache_rb_custom).setChecked(True)
    mode_layout.addWidget(host._cache_rb_current)
    mode_layout.addWidget(host._cache_rb_custom)
    cache_layout.addWidget(mode_group)

    limits_form = form_layout()
    count_spin = QSpinBox()
    count_spin.setObjectName("cacheCountSpin")
    count_spin.setRange(10, 100000)
    count_spin.setValue(as_int(host.settings.value("thumbs/cache_count", 200), 200))
    form_row(limits_form, "Количество:", count_spin)
    count_spin.setEnabled(host._cache_rb_custom.isChecked())
    host._cache_rb_custom.toggled.connect(lambda c: count_spin.setEnabled(c))

    prefetch_spin = QSpinBox()
    prefetch_spin.setObjectName("cachePrefetchSpin")
    prefetch_spin.setRange(100, 100000)
    prefetch_spin.setValue(as_int(host.settings.value("view/prefetch_count", 2000), 2000))
    form_row(limits_form, "Предзагрузка файлов:", prefetch_spin)

    ram_spin = QSpinBox()
    ram_spin.setObjectName("thumbRamBudget")
    ram_spin.setRange(MIN_BUDGET_MB, MAX_BUDGET_MB)
    ram_spin.setValue(host._thumb_ram_budget())
    form_row(limits_form, "Бюджет миниатюр в RAM (МБ):", ram_spin)

    features_size_spin = QSpinBox()
    features_size_spin.setObjectName("featuresSizeSpin")
    features_size_spin.setRange(1, 500)
    features_size_spin.setValue(as_int(host.settings.value("features/max_size_gb", 50), 50))
    form_row(limits_form, "Макс. кэш признаков (ГБ):", features_size_spin)
    cache_layout.addLayout(limits_form)

    separator(cache_layout)

    # Группа 3 — превью видео (настройка и действие рядом)
    section_title(cache_layout, "Превью видео")
    video_form = form_layout()
    video_pct_spin = QSpinBox()
    video_pct_spin.setObjectName("videoPctSpin")
    video_pct_spin.setRange(0, 100)
    video_pct_spin.setValue(as_int(host.settings.value("video/preview_pct", 10), 10))
    form_row(video_form, "Превью видео (%):", video_pct_spin)
    cache_layout.addLayout(video_form)
    regen_row = QHBoxLayout()
    regen_row.setContentsMargins(LABEL_W + 12, 0, 0, 0)
    regen_btn = compact_button("Обновить превью видео")
    regen_btn.clicked.connect(lambda: start_operation("regen_video", None, "Обновление превью видео"))
    regen_row.addWidget(regen_btn)
    regen_row.addStretch(1)
    cache_layout.addLayout(regen_row)

    cache_layout.addStretch(1)

    cache_scroll.setWidget(cache_content)
    
    # Store scrollbar reference for position persistence
    host._cache_scrollbar = cache_scroll.verticalScrollBar()
    host._restore_cache_scroll_position()
    host._cache_scrollbar.valueChanged.connect(host._save_cache_scroll_position)

    tabs.addTab(cache_scroll, "Кэш")

    layout.addWidget(tabs)
    btns = QHBoxLayout()
    ok = PushButton("OK")
    cancel = PushButton("Отмена")
    btns.addStretch(1)
    btns.addWidget(ok)
    btns.addWidget(cancel)
    layout.addLayout(btns)
    host._settings_ok_btn = ok
    ok.clicked.connect(dlg.accept)
    cancel.clicked.connect(dlg.reject)

    # Initial validation
    host._validate_data_dir(host._data_dir_edit.text())

    if dlg.exec() == QDialog.DialogCode.Accepted:
        # применить
        host.settings.setValue("ui/language", lang_combo.currentData())
        theme_key = "dark" if theme_combo.currentIndex() == 0 else "light"
        host.settings.setValue("theme", theme_key)
        host._set_theme(theme_key)
        host.settings.setValue("view/startup_page", startup_combo.currentData())
        ts_key = ("small", "medium", "large", "huge")[thumb_combo.currentIndex()]
        host.settings.setValue("thumb_size", ts_key)
        host._set_thumb_size(ts_key)
        srt_key = ("name", "date", "size")[sort_combo.currentIndex()]
        host.settings.setValue("sort", srt_key)
        host._sort = srt_key

        # Folder sort settings: ключ — из «Сортировки папок», направление —
        # из отдельного «Порядка для папок» (как в меню «Вид → Папки»)
        fs_key = ("name", "count", "size", "date")[
            max(0, min(3, folder_sort_combo.currentIndex()))
        ]
        fs_desc = folder_order_combo.currentIndex() == 1
        host.settings.setValue("folder_sort", fs_key)
        host.settings.setValue("folder_sort_dir", "desc" if fs_desc else "asc")
        host._folder_sort = fs_key
        host._folder_sort_desc = fs_desc
        for k, act in host._folder_sort_actions.items():
            act.setChecked(k == fs_key)
        host._folder_asc_act.setChecked(not fs_desc)
        host._folder_desc_act.setChecked(fs_desc)

        # File order
        file_desc = file_order_combo.currentIndex() == 1
        host.settings.setValue("sort_dir", "desc" if file_desc else "asc")
        host._sort_desc = file_desc
        host._sort_asc_act.setChecked(not file_desc)
        host._sort_desc_act.setChecked(file_desc)

        host._refresh_current_view()

        # scan settings
        host.settings.setValue("scan/startup", startup_cb.isChecked())
        host.settings.setValue("scan/startup_delay_s", delay_spin.value())
        host.settings.setValue("scan/periodic", periodic_cb.isChecked())
        host.settings.setValue("scan/interval_min", interval_spin.value())
        host._apply_scan_settings()
        if host._hash_chk.isChecked() != host._hash_enabled():
            host._on_hash_toggled(host._hash_chk.isChecked())
        host.settings.setValue("hash/rebuild_only_new", host._hash_rebuild_new_cb.isChecked())
        host.settings.setValue("duplicates/embedding_space", space_combo.currentData())
        host.settings.setValue("duplicates/search_backend", backend_combo.currentData())
        host.settings.setValue("duplicates/knn_k", knn_spin.value())
        host.settings.setValue("duplicates/max_verify_pairs", verify_spin.value())
        host.settings.setValue("duplicates/view_mode", view_mode_combo.currentData())
        host.settings.setValue("duplicates/search_threshold_pct", search_thr_spin.value())

        # database auto-optimize
        host.settings.setValue("db/auto_optimize", auto_opt_cb.isChecked())
        host.settings.setValue("db/auto_optimize_days", auto_opt_days.value())

        # cache
        if host._cache_rb_current.isChecked():
            mode = "current"
        else:
            mode = "custom"
        host.settings.setValue("thumbs/cache_mode", mode)
        host.settings.setValue("thumbs/cache_count", count_spin.value())
        host.settings.setValue("view/prefetch_count", prefetch_spin.value())
        host.settings.setValue("thumbs/ram_budget_mb", ram_spin.value())
        host.model.thumb_cache.set_budget(ram_spin.value())
        host._update_cache_info_label()
        host.settings.setValue("video/preview_pct", video_pct_spin.value())
        host.settings.setValue("cache/video", host._cache_video_cb.isChecked())
        host.settings.setValue("cache/images", host._cache_images_cb.isChecked())
        host.settings.setValue("features/max_size_gb", features_size_spin.value())
        host.settings.setValue("ml/enabled", ml_enabled_cb.isChecked())
        host.settings.setValue("ml/batch_size", ml_batch_spin.value())
        host.settings.setValue("ml/threads", ml_threads_spin.value())

        # типы файлов: применяем локальную копию только при OK
        if hasattr(host, "_ft_enabled_temp"):
            enabled = sorted(host._ft_enabled_temp)
            host.settings.setValue("file_types/enabled", ",".join(enabled))
            # без этого is_supported() продолжает использовать старый
            # ALLOWED_EXTS и изменения типов не применяются до рестарта
            from app import imaging
            imaging.set_allowed_exts(enabled)
            host._refresh_current_view()
        new_data_dir = host._data_dir_edit.text().strip()
        if new_data_dir and new_data_dir != str(host.settings.value("data_dir", "")):
            host.settings.setValue("data_dir", new_data_dir)
            QMessageBox.information(host, "Папка данных", "Перезапустите приложение для применения.")
        host.settings.sync()
        host.model.thumb_cache_limit = host._thumb_cache_limit()
        host.model._page_size = as_int(host.settings.value("view/prefetch_count", 2000), 2000)

