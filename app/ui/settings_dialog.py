"""Диалог настроек PhotoDesk.

Вынесен из ``MainWindow`` на этапе 1 архитектурного рефакторинга.
Функция получает ``host`` (главное окно) и сохраняет все его атрибуты —
``_cache_info_label``, ``_db_info_label``, objectName контролов и порядок
применения настроек остаются прежними.
"""

from __future__ import annotations

from app import scan_settings, theme
from app.config import as_bool, as_int
from app.duplicate_search import DEFAULT_KNN_K, DEFAULT_MAX_VERIFY_PAIRS
from app.i18n import set_language, t
from app.thumbnail_cache import MAX_BUDGET_MB, MIN_BUDGET_MB
from app.ui.settings_form import (
    LABEL_W,
    FormHelpers,
    build_file_types_tab,
    build_general_tab,
    build_view_tab,
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import PushButton


def open_settings(host) -> None:

    dlg = QDialog(host)
    dlg.setWindowTitle(t("settings_title", "Настройки"))
    dlg.resize(560, 480)

    def start_operation(operation, param=None, title=""):
        # диалог настроек модальный: закрываем его перед долгой операцией,
        # иначе главное окно остаётся заблокированным на весь скан
        dlg.accept()
        host._run_with_progress(operation, param, title)

    layout = QVBoxLayout(dlg)
    tabs = QTabWidget()

    pal = theme.current()
    form = FormHelpers()
    section_title = form.section_title
    separator = form.separator
    form_layout = form.form_layout
    form_row = form.form_row
    compact_button = form.compact_button

    # --- Общие ---
    general = build_general_tab(host)
    lang_combo = general.lang_combo
    close_combo = general.close_combo
    tabs.addTab(general.box, t("general", "Общие"))

    # --- Вид ---
    view = build_view_tab(host, form)
    theme_combo = view.theme_combo
    startup_combo = view.startup_combo
    thumb_combo = view.thumb_combo
    sort_combo = view.sort_combo
    folder_sort_combo = view.folder_sort_combo
    folder_order_combo = view.folder_order_combo
    file_order_combo = view.file_order_combo
    show_rating_cb = view.overlay.show_rating_cb
    show_tag_cb = view.overlay.show_tag_cb
    mode_checks = view.overlay.mode_checks
    overlay_size_combo = view.overlay.size_combo
    tabs.addTab(view.box, t("view", "Вид"))


    # --- Типы файлов ---
    tabs.addTab(build_file_types_tab(host), t("file_types", "Типы файлов"))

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
    section_title(db_layout, t("maintenance", "Автообслуживание"))
    db_form = form_layout()
    cfg = scan_settings.load(host.settings)

    startup_cb = QCheckBox(t("scan_on_start", "Сканировать при запуске"))
    startup_cb.setChecked(as_bool(cfg["scan/startup"], True))
    db_layout.addWidget(startup_cb)

    delay_spin = QSpinBox()
    delay_spin.setObjectName("scanDelaySpin")
    delay_spin.setRange(0, 3600)  # те же пределы, что в менеджере папок
    delay_spin.setValue(as_int(cfg["scan/startup_delay_s"], 15))
    form_row(db_form, t("scan_delay", "Задержка старта (с):"), delay_spin)
    delay_spin.setEnabled(startup_cb.isChecked())
    startup_cb.toggled.connect(delay_spin.setEnabled)
    db_layout.addLayout(db_form)

    periodic_cb = QCheckBox(t("periodic_scan", "Периодическое сканирование"))
    periodic_cb.setChecked(as_bool(cfg["scan/periodic"], True))
    db_layout.addWidget(periodic_cb)

    interval_form = form_layout()
    interval_spin = QSpinBox()
    interval_spin.setObjectName("scanIntervalSpin")
    interval_spin.setRange(1, 1440)  # те же пределы, что в менеджере папок
    interval_spin.setValue(as_int(cfg["scan/interval_min"], 10))
    form_row(interval_form, t("scan_interval", "Интервал (мин):"), interval_spin)
    interval_spin.setEnabled(periodic_cb.isChecked())
    periodic_cb.toggled.connect(interval_spin.setEnabled)
    db_layout.addLayout(interval_form)

    auto_opt_cb = QCheckBox(t("auto_optimize_days", "Автоматически оптимизировать базу каждые"))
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
    form_row(auto_opt_form, t("period", "Период:"), auto_opt_days)
    db_layout.addLayout(auto_opt_form)

    backup_cb = QCheckBox(t("backup_enabled", "Бэкап"))
    backup_cb.setObjectName("backupEnabledCb")
    backup_cb.setChecked(as_bool(host.settings.value("backups/enabled", False), False))
    db_layout.addWidget(backup_cb)

    separator(db_layout)

    # --- Хеширование ---
    section_title(db_layout, t("hashing", "Хеширование"))
    host._hash_chk = QCheckBox(t("hash_background", "Фоновое хеширование"))
    host._hash_chk.setChecked(host._hash_enabled())
    db_layout.addWidget(host._hash_chk)
    host._hash_rebuild_new_cb = QCheckBox(t("hash_only_new", "Только новые или изменённые"))
    host._hash_rebuild_new_cb.setObjectName("hashRebuildNewCb")
    host._hash_rebuild_new_cb.setChecked(as_bool(host.settings.value("hash/rebuild_only_new", True), True))
    # дочерняя опция — с лёгким отступом и неактивна без хеширования
    host._hash_rebuild_new_cb.setStyleSheet(f"margin-left: 20px; color: {pal['muted']};")
    host._hash_rebuild_new_cb.setEnabled(host._hash_chk.isChecked())
    host._hash_chk.toggled.connect(host._hash_rebuild_new_cb.setEnabled)
    db_layout.addWidget(host._hash_rebuild_new_cb)
    rehash_row = QHBoxLayout()
    rehash_btn = compact_button(t("rehash_all", "Перехешировать всё"))
    rehash_btn.clicked.connect(host._rehash_all)
    rehash_row.addWidget(rehash_btn)
    rehash_row.addStretch(1)
    db_layout.addLayout(rehash_row)

    separator(db_layout)

    # --- Поиск дубликатов: ANN-бэкенд и пространство признаков ---
    section_title(db_layout, t("duplicate_search", "Поиск дубликатов"))
    from app.vector_search import available_backends

    dup_search_hint = QLabel(
        t(
            "duplicate_search_hint",
            "Рекомендуем HNSW + DINOv2/DINOv3. HNSW/FAISS/LSH выбирают кандидатов, "
            "а DINOv2/DINOv3/OpenCV сравнивают изображения. Для полного нейро-поиска "
            "дождитесь окончания фоновой индексации в «Очереди задач».",
        )
    )
    from app import onnx_embeddings as ml
    dup_search_hint.setObjectName("duplicateSearchHint")
    dup_search_hint.setWordWrap(True)
    dup_search_hint.setStyleSheet(f"color: {theme.current()['muted']};")
    db_layout.addWidget(dup_search_hint)

    backend_names = {
        "hnsw": t("alg_hnsw", "HNSW (рекомендуется)"),
        "faiss": "FAISS",
        "lsh": t("alg_lsh", "LSH (без зависимостей)"),
    }
    backend_combo = QComboBox()
    backend_combo.setObjectName("searchBackendCombo")
    saved_backend = str(host.settings.value("duplicates/search_backend", "hnsw"))
    for name in available_backends():
        backend_combo.addItem(backend_names.get(name, name), name)
    idx = backend_combo.findData(saved_backend)
    if idx >= 0:
        backend_combo.setCurrentIndex(idx)
    backend_combo.setToolTip(
        t(
            "search_backend_tip",
            "Способ поиска ближайших кандидатов. Рекомендуется HNSW; "
            "если он недоступен, приложение может использовать другой backend.",
        )
    )
    space_combo = QComboBox()
    space_combo.setObjectName("embeddingSpaceCombo")
    space_combo.addItem(t("feat_opencv", "OpenCV-дескриптор (альтернатива)"), "semantic")
    space_combo.addItem(
        t("feat_dinov2", "DINOv2-small ONNX (384, рекомендуется)"), "dinov2_small"
    )
    space_combo.addItem(
        t("feat_dinov3", "DINOv3-small ONNX (384)"), "dinov3_small"
    )
    saved_space = str(host.settings.value("duplicates/embedding_space", "dinov2_small"))
    if saved_space != "semantic":
        saved_space = ml.normalize_space(saved_space)
    space_idx = space_combo.findData(saved_space)
    if space_idx >= 0:
        space_combo.setCurrentIndex(space_idx)
    space_combo.setToolTip(
        t(
            "embedding_space_tip",
            "Признаки, по которым сравниваются фотографии. DINOv2/DINOv3 обычно находят "
            "больше визуально похожих кадров, но требуют готового фонового индекса.",
        )
    )
    view_mode_combo = QComboBox()
    view_mode_combo.setObjectName("dupViewModeCombo")
    view_mode_combo.addItem(t("view_normal", "Обычный просмотр"), "normal")
    view_mode_combo.addItem(t("view_compare", "Сравнение с эталоном"), "compare")
    saved_mode = str(host.settings.value("duplicates/view_mode", "normal"))
    mode_idx = view_mode_combo.findData(saved_mode)
    if mode_idx >= 0:
        view_mode_combo.setCurrentIndex(mode_idx)

    ann_form = form_layout()
    form_row(ann_form, t("candidate_backend", "Поиск кандидатов:"), backend_combo)
    form_row(ann_form, t("features", "Признаки изображений:"), space_combo)

    search_thr_spin = QSpinBox()
    search_thr_spin.setObjectName("dupSearchThresholdSpin")
    search_thr_spin.setRange(50, 95)
    search_thr_spin.setSuffix(" %")
    search_thr_spin.setValue(as_int(host.settings.value("duplicates/search_threshold_pct", 70), 70))
    search_thr_spin.setToolTip(t("threshold_tip", "Порог при поиске; ползунок в результатах фильтрует по реальной оценке"))
    form_row(ann_form, t("threshold", "Порог поиска:"), search_thr_spin)
    form_row(ann_form, t("dup_view", "Просмотр дубликатов:"), view_mode_combo)

    knn_spin = QSpinBox()
    knn_spin.setObjectName("searchKnnSpin")
    knn_spin.setRange(4, 128)
    knn_spin.setValue(as_int(host.settings.value("duplicates/knn_k", DEFAULT_KNN_K), DEFAULT_KNN_K))
    form_row(ann_form, t("neighbors", "Соседей:"), knn_spin)

    verify_spin = QSpinBox()
    verify_spin.setObjectName("maxVerifyPairsSpin")
    verify_spin.setRange(0, 1_000_000)
    verify_spin.setSingleStep(10_000)
    verify_spin.setSpecialValueText(t("unlimited", "без ограничения"))
    verify_spin.setValue(as_int(host.settings.value("duplicates/max_verify_pairs", DEFAULT_MAX_VERIFY_PAIRS), DEFAULT_MAX_VERIFY_PAIRS))
    form_row(ann_form, t("verify_pairs", "Пар на проверку:"), verify_spin)
    db_layout.addLayout(ann_form)

    separator(db_layout)

    # --- Нейро-поиск: DINOv2/DINOv3 ONNX ---
    section_title(db_layout, t("ml_section", "Нейро-поиск (DINOv2/DINOv3)"))

    ml_enabled_cb = QCheckBox(t("ml_index_all", "Фоново индексировать библиотеку через DINOv2/DINOv3"))
    ml_enabled_cb.setObjectName("mlEnabledCb")
    ml_enabled_cb.setChecked(as_bool(host.settings.value("ml/enabled", True), True))
    ml_enabled_cb.setToolTip(
        t(
            "ml_index_all_tip",
            "Индекс строится в фоне. Пока индексация не завершена, нейро-поиск "
            "использует только фото с уже готовыми векторами выбранной модели. "
            "Следите за прогрессом в «Очереди задач».",
        )
    )
    db_layout.addWidget(ml_enabled_cb)
    ml_form = form_layout()
    ml_batch_spin = QSpinBox()
    ml_batch_spin.setObjectName("mlBatchSpin")
    ml_batch_spin.setRange(1, 64)
    ml_batch_spin.setValue(as_int(host.settings.value("ml/batch_size", 24), 24))
    form_row(ml_form, t("batch_size", "Размер батча:"), ml_batch_spin)
    ml_threads_spin = QSpinBox()
    ml_threads_spin.setObjectName("mlThreadsSpin")
    ml_threads_spin.setRange(1, 8)
    ml_threads_spin.setValue(as_int(host.settings.value("ml/threads", 4), 4))
    form_row(ml_form, t("cpu_threads", "Потоки CPU:"), ml_threads_spin)
    db_layout.addLayout(ml_form)
    rebuild_ml_btn = compact_button(t("rebuild_ml", "Перестроить ML-индекс"))
    rebuild_ml_btn.clicked.connect(host._rebuild_ml_index)
    db_layout.addWidget(rebuild_ml_btn)

    def _selected_neural_space() -> str:
        current = str(space_combo.currentData() or "")
        if current in ml.MODEL_SPECS:
            return current
        saved = str(host.settings.value("ml/model_space", "") or "")
        if saved in ml.MODEL_SPECS:
            return saved
        return ml.DEFAULT_SPEC.space

    def _refresh_ml_rebuild_button():
        spec = ml.get_spec(_selected_neural_space())
        rebuild_ml_btn.setEnabled(ml.is_available(spec=spec))
        rebuild_ml_btn.setToolTip(
            t(
                "rebuild_ml_tip_fmt",
                "Удалить все векторы {model} и вычислить их заново (в фоне, несколько часов)",
            ).format(model=spec.display_name)
        )

    space_combo.currentIndexChanged.connect(lambda _idx: _refresh_ml_rebuild_button())
    _refresh_ml_rebuild_button()

    separator(db_layout)

    # --- Действия (тяжёлые и деструктивные) ---
    section_title(db_layout, t("actions", "Действия"))
    db_actions = QHBoxLayout()
    db_actions.setSpacing(8)
    b2 = compact_button(t("update_db", "Обновить базу"))
    b2.setToolTip(t("full_scan_tip", "Полное сканирование всех отслеживаемых папок"))
    b2.clicked.connect(lambda: start_operation("scan", True, t("db_update_title", "Обновление базы")))
    b3 = compact_button(t("optimize_db", "Оптимизация базы…"))
    b3.clicked.connect(lambda: start_operation("optimize", None, t("db_optimize_title", "Оптимизация базы данных")))
    db_actions.addWidget(b2)
    db_actions.addWidget(b3)
    db_actions.addStretch(1)
    db_layout.addLayout(db_actions)

    separator(db_layout)
    section_title(db_layout, t("extra", "Дополнительно"))
    b4 = compact_button(t("reset_dups", "Сбросить результаты поиска дубликатов…"))
    b4.setStyleSheet(f"color: {pal['muted']};")
    b4.setToolTip(
        t("reset_dups_tip", "Удалить все сохранённые группы точных и похожих дубликатов из кэша базы данных. Поиск придётся запускать заново.")
    )
    b4.clicked.connect(lambda: start_operation("reset_duplicates", None, t("dups_reset_title", "Сброс кэша дубликатов")))
    b4_row = QHBoxLayout()
    b4_row.addWidget(b4)
    b4_row.addStretch(1)
    db_layout.addLayout(b4_row)

    db_layout.addStretch(1)
    db_scroll.setWidget(db_content)
    tabs.addTab(tab_db, t("database", "База данных"))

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
    clear_cache_btn = compact_button(t("clear_cache", "Очистить кэш"))
    clear_cache_btn.setToolTip(t("clear_cache_tip", "Удалить все файлы кэша миниатюр"))
    clear_cache_btn.clicked.connect(host._clear_cache)
    status_l.addWidget(clear_cache_btn)
    clear_feature_cache_btn = compact_button(
        t("clear_feature_cache", "Очистить кэш признаков")
    )
    clear_feature_cache_btn.setObjectName("clearFeatureCacheBtn")
    clear_feature_cache_btn.setToolTip(
        t(
            "clear_feature_cache_tip",
            "Удалить файлы кэша ORB-признаков (пересоздаются при поиске дубликатов)",
        )
    )
    clear_feature_cache_btn.clicked.connect(host._clear_feature_cache)
    status_l.addWidget(clear_feature_cache_btn)
    cache_layout.addWidget(status_bar)

    # Группа 1 — что кэшировать
    section_title(cache_layout, t("cache_what", "Что кэшировать"))
    cache_types_group = QWidget()
    cache_types_layout = QHBoxLayout(cache_types_group)
    cache_types_layout.setContentsMargins(12, 0, 0, 0)
    cache_types_layout.setSpacing(16)
    host._cache_video_cb = QCheckBox(t("cache_video_preview", "Кэшировать превью видео"))
    host._cache_video_cb.setChecked(as_bool(host.settings.value("cache/video", True), True))
    cache_types_layout.addWidget(host._cache_video_cb)
    # Migration: старый ключ cache/raw → cache/images
    cache_images_val = host.settings.value("cache/images")
    if cache_images_val is None:
        cache_images_val = host.settings.value("cache/raw", True)
    host._cache_images_cb = QCheckBox(t("cache_image_preview", "Кэшировать превью изображений"))
    host._cache_images_cb.setChecked(as_bool(cache_images_val, True))
    cache_types_layout.addWidget(host._cache_images_cb)
    cache_types_layout.addStretch(1)
    cache_layout.addWidget(cache_types_group)

    separator(cache_layout)

    # Группа 2 — область предзагрузки и лимиты
    section_title(cache_layout, t("cache_scope", "Область предзагрузки и лимиты"))
    mode_group = QWidget()
    mode_layout = QVBoxLayout(mode_group)
    mode_layout.setContentsMargins(12, 0, 0, 0)
    mode_layout.setSpacing(6)
    host._cache_rb_current = QRadioButton(t("prefetch_scope_current", "Только текущая папка"))
    host._cache_rb_custom = QRadioButton(t("prefetch_scope_count", "Заданное количество"))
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
    form_row(limits_form, t("prefetch_count", "Количество:"), count_spin)
    count_spin.setEnabled(host._cache_rb_custom.isChecked())
    host._cache_rb_custom.toggled.connect(lambda c: count_spin.setEnabled(c))

    prefetch_spin = QSpinBox()
    prefetch_spin.setObjectName("cachePrefetchSpin")
    prefetch_spin.setRange(100, 100000)
    prefetch_spin.setValue(as_int(host.settings.value("view/prefetch_count", 2000), 2000))
    form_row(limits_form, t("prefetch_files", "Предзагрузка файлов:"), prefetch_spin)

    ram_spin = QSpinBox()
    ram_spin.setObjectName("thumbRamBudget")
    ram_spin.setRange(MIN_BUDGET_MB, MAX_BUDGET_MB)
    ram_spin.setValue(host._thumb_ram_budget())

    # четыре предустановки + пятое поле ручного ввода (сам spinbox ниже)
    ram_presets = (1024, 2048, 3072, 4096)
    ram_preset_combo = QComboBox()
    ram_preset_combo.setObjectName("thumbRamPresets")
    for value in ram_presets:
        ram_preset_combo.addItem(f"{value} {t('mb', 'МБ')}", value)
    ram_preset_combo.addItem(t("custom_value", "Своё значение:"), 0)
    preset_index = ram_presets.index(ram_spin.value()) if ram_spin.value() in ram_presets else len(ram_presets)
    ram_preset_combo.setCurrentIndex(preset_index)
    def _on_ram_preset(index):
        value = ram_preset_combo.itemData(index)
        if value:
            ram_spin.setValue(int(value))
    ram_preset_combo.currentIndexChanged.connect(_on_ram_preset)
    form_row(limits_form, t("ram_presets", "Предустановки бюджета:"), ram_preset_combo)
    form_row(limits_form, t("thumb_budget", "Бюджет миниатюр в RAM (МБ):"), ram_spin)

    features_size_spin = QSpinBox()
    features_size_spin.setObjectName("featuresSizeSpin")
    features_size_spin.setRange(1, 500)
    features_size_spin.setValue(as_int(host.settings.value("features/max_size_gb", 50), 50))
    form_row(limits_form, t("feature_cache", "Макс. кэш признаков (ГБ):"), features_size_spin)
    cache_layout.addLayout(limits_form)

    separator(cache_layout)

    # Группа 3 — превью видео (настройка и действие рядом)
    section_title(cache_layout, t("video_preview", "Превью видео"))
    video_form = form_layout()
    video_pct_spin = QSpinBox()
    video_pct_spin.setObjectName("videoPctSpin")
    video_pct_spin.setRange(0, 100)
    video_pct_spin.setValue(as_int(host.settings.value("video/preview_pct", 10), 10))
    form_row(video_form, t("video_preview_pct", "Превью видео (%):"), video_pct_spin)
    cache_layout.addLayout(video_form)
    regen_row = QHBoxLayout()
    regen_row.setContentsMargins(LABEL_W + 12, 0, 0, 0)
    regen_btn = compact_button(t("refresh_video_previews", "Обновить превью видео"))
    regen_btn.clicked.connect(lambda: start_operation("regen_video", None, t("video_refresh_title", "Обновление превью видео")))
    regen_row.addWidget(regen_btn)
    regen_row.addStretch(1)
    cache_layout.addLayout(regen_row)

    cache_layout.addStretch(1)

    cache_scroll.setWidget(cache_content)
    
    # Store scrollbar reference for position persistence
    host._cache_scrollbar = cache_scroll.verticalScrollBar()
    host._restore_cache_scroll_position()
    host._cache_scrollbar.valueChanged.connect(host._save_cache_scroll_position)

    tabs.addTab(cache_scroll, t("cache_tab", "Кэш"))

    # Подсказки по параметрам: пользователю нужен контекст там, где одних подписей мало
    tips = (
        (lang_combo, "tip_language"), (theme_combo, "tip_theme"),
        (startup_combo, "tip_startup"), (thumb_combo, "tip_thumb_size"),
        (sort_combo, "tip_sort_photos"), (folder_sort_combo, "tip_sort_folders"),
        (folder_order_combo, "tip_order"), (file_order_combo, "tip_order"),
        (startup_cb, "tip_scan_on_start"), (delay_spin, "tip_scan_delay"),
        (periodic_cb, "tip_periodic_scan"), (interval_spin, "tip_scan_interval"),
        (auto_opt_cb, "tip_auto_optimize"), (auto_opt_days, "tip_auto_optimize"),
        (backup_cb, "tip_backup_enabled"),
        (host._hash_chk, "tip_hash"), (host._hash_rebuild_new_cb, "tip_hash_only_new"),
        (backend_combo, "tip_algorithm"), (space_combo, "tip_features"),
        (view_mode_combo, "tip_dup_view"), (knn_spin, "tip_neighbors"),
        (verify_spin, "tip_verify_pairs"), (ml_enabled_cb, "tip_ml_index"),
        (ml_batch_spin, "tip_batch"), (ml_threads_spin, "tip_threads"),
        (host._cache_rb_current, "tip_prefetch_scope"), (host._cache_rb_custom, "tip_prefetch_scope"),
        (count_spin, "tip_prefetch_count"), (prefetch_spin, "tip_prefetch_count"),
        (ram_preset_combo, "tip_thumb_budget"), (ram_spin, "tip_thumb_budget"), (features_size_spin, "tip_feature_cache"),
        (video_pct_spin, "tip_video_preview"),
    )
    for widget, key in tips:
        default = {
            "tip_language": "Язык интерфейса. Для полного применения перезапустите приложение.",
            "tip_theme": "Цветовая схема окна: тёмная или светлая.",
            "tip_startup": "Что показывать при запуске: пустую страницу или последнюю открытую папку.",
            "tip_thumb_size": "Размер эскизов в библиотеке и в результатах поиска дубликатов.",
            "tip_sort_photos": "Поле, по которому упорядочиваются фото в ленте.",
            "tip_sort_folders": "Поле сортировки папок в левом дереве/списке.",
            "tip_order": "Направление сортировки: по возрастанию или по убыванию.",
            "tip_scan_on_start": "Сканировать отслеживаемые папки сразу после запуска приложения.",
            "tip_scan_delay": "Пауза перед первым автосканом, чтобы не тормозить запуск.",
            "tip_periodic_scan": "Повторять сканирование через заданный интервал.",
            "tip_scan_interval": "Интервал между автоматическими сканами в минутах.",
            "tip_auto_optimize": "Периодически оптимизировать базу данных (VACUUM) для скорости работы.",
            "tip_backup_enabled": "Автоматически создавать резервные копии catalog.db и similarity.db раз в сутки. Ручной бэкап из меню работает всегда.",
            "tip_hash": "Фоновое вычисление SHA-256 и dHash для поиска точных копий.",
            "tip_hash_only_new": "Пересчитывать хеши только для новых или изменённых файлов. Снимите галочку, чтобы при нажатии OK пересчитать хеши всех файлов заново.",
            "tip_algorithm": "HNSW/FAISS/LSH — способы быстрого отбора кандидатов, а не разные визуальные признаки.",
            "tip_features": "Признаки, по которым сравниваются фотографии. DINOv2/DINOv3 требуют готового фонового индекса.",
            "tip_dup_view": "Обычный просмотр или сравнение с эталоном рядом.",
            "tip_neighbors": "Сколько ближайших соседей искать для каждого фото: больше — выше полнота, но медленнее.",
            "tip_verify_pairs": "Лимит пар для дорогой геометрической проверки; 0 — без ограничения.",
            "tip_ml_index": "Индекс строится в фоне для выбранной DINO-модели. До завершения поиск видит только фото с готовыми векторами; прогресс показан в «Очереди задач».",
            "tip_batch": "Сколько фото за раз обрабатывает модель: больше — быстрее, но больше памяти.",
            "tip_threads": "Число потоков CPU для модели DINOv2/DINOv3.",
            "tip_rebuild_ml": "Удалить все DINOv2-векторы и вычислить их заново (в фоне, несколько часов).",
            "tip_prefetch_scope": "Где хранить кэш миниатюр: только для текущей папки или заданное число фото.",
            "tip_prefetch_count": "Сколько фото держит предзагрузка миниатюр.",
            "tip_thumb_budget": "Лимит памяти под миниатюры; при превышении старые записи выгружаются.",
            "tip_feature_cache": "Максимальный объём кэша признаков на диске.",
            "tip_video_preview": "Процент кадра видео, используемый для превью.",
        }[key]
        widget.setToolTip(t(key, default))

    layout.addWidget(tabs)
    btns = QHBoxLayout()
    ok = PushButton("OK")
    cancel = PushButton(t("cancel", "Отмена"))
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
        selected_language = str(lang_combo.currentData())
        language_changed = selected_language != str(host.settings.value("ui/language", "ru"))
        host.settings.setValue("ui/language", selected_language)
        host.settings.setValue("ui/close_action", close_combo.currentData())
        set_language(selected_language)
        if language_changed and hasattr(host, "_retranslate_ui"):
            # Меню и другие статичные подписи создаются один раз в __init__:
            # без явного пересоздания смена языка видна только в новых диалогах.
            host._retranslate_ui()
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
        rebuild_only_new = host._hash_rebuild_new_cb.isChecked()
        # Флажок — разовое действие: снятая галочка означает «перехешировать
        # всё сейчас»; после полного прохода режим снова инкрементальный.
        host.settings.setValue("hash/rebuild_only_new", True)
        if not rebuild_only_new and host._hash_enabled():
            host._rehash_all()
        host.settings.setValue("duplicates/search_backend", backend_combo.currentData())
        host.settings.setValue("duplicates/knn_k", knn_spin.value())
        host.settings.setValue("duplicates/max_verify_pairs", verify_spin.value())
        host.settings.setValue("duplicates/view_mode", view_mode_combo.currentData())
        host.settings.setValue("duplicates/search_threshold_pct", search_thr_spin.value())

        # database auto-optimize
        host.settings.setValue("db/auto_optimize", auto_opt_cb.isChecked())
        host.settings.setValue("db/auto_optimize_days", auto_opt_days.value())
        host.settings.setValue("backups/enabled", backup_cb.isChecked())
        if hasattr(host, "_apply_backup_enabled"):
            host._apply_backup_enabled(backup_cb.isChecked())

        # cache
        if host._cache_rb_current.isChecked():
            mode = "current"
        else:
            mode = "custom"
        host.settings.setValue("thumbs/cache_mode", mode)
        host.settings.setValue("thumbs/cache_count", count_spin.value())
        host.settings.setValue("view/prefetch_count", prefetch_spin.value())
        host.settings.setValue("view/show_rating_badges", show_rating_cb.isChecked())
        host.settings.setValue("view/show_tag_chips", show_tag_cb.isChecked())
        from app.models import MODES_ALL

        enabled_modes = [k for k in MODES_ALL if mode_checks[k].isChecked()]
        host.settings.setValue("view/card_overlay_modes", ",".join(enabled_modes))
        # старый одиночный ключ больше не используется; чистим, чтобы не
        # путать миграцию при следующем запуске
        host.settings.remove("view/card_overlay_scope")
        host.settings.setValue("view/card_overlay_size", overlay_size_combo.currentData())
        host.model.show_rating_badges = show_rating_cb.isChecked()
        host.model.show_tag_chips = show_tag_cb.isChecked()
        host.model.overlay_modes = set(enabled_modes)
        host.model.overlay_size = overlay_size_combo.currentData()
        host._refresh_current_view()
        host.settings.setValue("thumbs/ram_budget_mb", ram_spin.value())
        host.model.thumb_cache.set_budget(ram_spin.value())
        host._update_cache_info_label()
        host.settings.setValue("video/preview_pct", video_pct_spin.value())
        host.settings.setValue("cache/video", host._cache_video_cb.isChecked())
        host.settings.setValue("cache/images", host._cache_images_cb.isChecked())
        host.settings.setValue("features/max_size_gb", features_size_spin.value())
        old_ml_enabled = as_bool(host.settings.value("ml/enabled", True), True)
        old_ml_space = str(host.settings.value("ml/model_space", "") or "")
        old_ml_space_eff = (
            old_ml_space if old_ml_space in ml.MODEL_SPECS else ml.DEFAULT_SPEC.space
        )
        new_ml_enabled = ml_enabled_cb.isChecked()
        host.settings.setValue("ml/enabled", new_ml_enabled)
        host.settings.setValue("ml/batch_size", ml_batch_spin.value())
        host.settings.setValue("ml/threads", ml_threads_spin.value())
        selection_space = str(space_combo.currentData() or "dinov2_small")
        host.settings.setValue("duplicates/embedding_space", selection_space)
        if selection_space in ml.MODEL_SPECS:
            new_ml_space = selection_space
        else:
            new_ml_space = old_ml_space_eff
        host.settings.setValue("ml/model_space", new_ml_space)
        if new_ml_enabled != old_ml_enabled and hasattr(host, "_apply_ml_enabled"):
            host._apply_ml_enabled(new_ml_enabled)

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
            QMessageBox.information(host, t("data_dir_msg", "Папка данных"), t("restart_hint", "Перезапустите приложение для применения."))
        host.settings.sync()
        if new_ml_space != old_ml_space_eff and hasattr(host, "_apply_ml_model_space"):
            host._apply_ml_model_space(new_ml_space)
        host.model.thumb_cache_limit = host._thumb_cache_limit()
        host.model._page_size = as_int(host.settings.value("view/prefetch_count", 2000), 2000)

