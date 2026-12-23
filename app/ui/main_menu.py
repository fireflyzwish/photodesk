"""Главное меню MainWindow.

Вынесено из MainWindowUIMixin:_build_menu без изменения semantics: функция
только создаёт QAction/QMenu и подключает их к методам host. Все атрибуты
по-прежнему выставляются на host, поэтому тесты и _restore_state working как раньше.
"""

from __future__ import annotations

from app.i18n import t
from PySide6.QtGui import QAction, QActionGroup


def build_main_menu(host) -> None:
    bar = host.menuBar()
    # Меню пересоздаётся при смене языка: старые QAction удаляем, иначе
    # переводится только новый слой пунктов, а пользователь видит дубли.
    bar.clear()

    file_menu = bar.addMenu(t("menu_file", "Файл"))
    open_act = QAction(t('ui_d149582cec59', "Открыть папку…"), host)
    open_act.triggered.connect(host._open_folder_dialog)
    file_menu.addAction(open_act)
    file_menu.addSeparator()
    del_act = QAction(t('ui_81fe5bce7000', "Удалить выбранное"), host)
    del_act.triggered.connect(host._delete_selected)
    file_menu.addAction(del_act)
    file_menu.addSeparator()
    exit_act = QAction(t('ui_c42457057d1a', "Выход"), host)
    exit_act.triggered.connect(host._quit_app)
    file_menu.addAction(exit_act)

    # «Вид» — подменю для файлов и папок: сортировка + порядок отображения
    host._view_menu = bar.addMenu(t("menu_view", "Вид"))

    # вместо клавиши F11: полноэкранный режим доступен из меню
    fullscreen_act = QAction(t('ui_014461c4a327', "Полноэкранный просмотр"), host)
    fullscreen_act.triggered.connect(lambda: host.photo_page._toggle_fullscreen())
    host._view_menu.addAction(fullscreen_act)
    host._view_menu.addSeparator()

    files_menu = host._view_menu.addMenu(t("menu_files", "Файлы"))
    host._sort_group = QActionGroup(host)
    host._sort_actions = {}
    for key, label in (("name", t("sort_name", "По имени")), ("date", t("sort_date", "По дате")), ("size", t("sort_size", "По размеру"))):
        act = QAction(label, host, checkable=True)
        act.setChecked(key == "name")
        act.triggered.connect(lambda _=False, k=key: host._set_sort(k))
        host._sort_group.addAction(act)
        files_menu.addAction(act)
        host._sort_actions[key] = act

    files_menu.addSeparator()
    host._sort_dir_group = QActionGroup(host)
    host._sort_asc_act = QAction(t('ui_a67f9c288678', "По возрастанию"), host, checkable=True)
    host._sort_desc_act = QAction(t('ui_e13ca2f9c43f', "По убыванию"), host, checkable=True)
    host._sort_asc_act.setChecked(True)
    host._sort_dir_group.addAction(host._sort_asc_act)
    host._sort_dir_group.addAction(host._sort_desc_act)
    host._sort_asc_act.triggered.connect(lambda: host._set_sort_dir(False))
    host._sort_desc_act.triggered.connect(lambda: host._set_sort_dir(True))
    files_menu.addAction(host._sort_asc_act)
    files_menu.addAction(host._sort_desc_act)

    # «Папки» — та же структура, что у «Файлов»: сортировка, разделитель,
    # порядок. Панель слева больше не содержит своих списков сортировки.
    folders_menu = host._view_menu.addMenu(t("menu_folders", "Папки"))
    host._folder_sort_group = QActionGroup(host)
    host._folder_sort_actions = {}
    for key, label in (
        ("name", t("sort_name", "По имени")),
        ("date", t("sort_date", "По дате")),
        ("size", t("sort_size", "По размеру")),
        ("count", t("sort_count", "По количеству")),
    ):
        act = QAction(label, host, checkable=True)
        act.setChecked(key == "name")
        act.triggered.connect(lambda _=False, k=key: host._set_folder_sort(k))
        host._folder_sort_group.addAction(act)
        folders_menu.addAction(act)
        host._folder_sort_actions[key] = act

    folders_menu.addSeparator()
    host._folder_dir_group = QActionGroup(host)
    host._folder_asc_act = QAction(t('ui_a67f9c288678', "По возрастанию"), host, checkable=True)
    host._folder_desc_act = QAction(t('ui_e13ca2f9c43f', "По убыванию"), host, checkable=True)
    host._folder_asc_act.setChecked(True)
    host._folder_dir_group.addAction(host._folder_asc_act)
    host._folder_dir_group.addAction(host._folder_desc_act)
    host._folder_asc_act.triggered.connect(lambda: host._set_folder_sort_dir(False))
    host._folder_desc_act.triggered.connect(lambda: host._set_folder_sort_dir(True))
    folders_menu.addAction(host._folder_asc_act)
    folders_menu.addAction(host._folder_desc_act)

    # «Размер эскизов»
    size_menu = bar.addMenu(t("menu_thumb_size", "Размер эскизов"))
    host._size_group = QActionGroup(host)
    host._size_actions = {}
    for key, label in (("small", t("thumb_small", "Маленькие")), ("medium", t("thumb_medium", "Средние")), ("large", t("thumb_large", "Большие")), ("huge", t("thumb_huge", "Огромные"))):
        act = QAction(label, host, checkable=True)
        act.setChecked(key == "medium")
        act.triggered.connect(lambda _=False, k=key: host._set_thumb_size(k))
        host._size_group.addAction(act)
        size_menu.addAction(act)
        host._size_actions[key] = act

    # «Тема»
    theme_menu = bar.addMenu(t("menu_theme", "Тема"))
    host._theme_group = QActionGroup(host)
    host._theme_actions = {}
    for key, label in (("light", t("theme_light", "Светлая")), ("dark", t("theme_dark", "Тёмная"))):
        act = QAction(label, host, checkable=True)
        act.setChecked(key == "dark")
        act.triggered.connect(lambda _=False, k=key: host._set_theme(k))
        host._theme_group.addAction(act)
        theme_menu.addAction(act)
        host._theme_actions[key] = act

    service_menu = bar.addMenu(t("menu_service", "Сервис"))

    # --- Настройки ---
    settings_act = QAction(t('ui_9d861982b098', "Настройки…"), host)
    settings_act.setStatusTip(t('ui_399333bd1a08', "Общие настройки приложения"))
    settings_act.triggered.connect(host._open_settings)
    service_menu.addAction(settings_act)

    # --- Инструменты ---
    tools_menu = service_menu.addMenu(t("menu_tools", "Инструменты"))
    host._dup_act = QAction(t('ui_3e4348aa06a6', "Поиск дубликатов"), host)
    host._dup_act.setStatusTip(
        t('ui_711ec825e929', "Найти одинаковые и похожие фото по библиотеке или текущей папке")
    )
    host._dup_act.triggered.connect(host._open_duplicates)
    tools_menu.addAction(host._dup_act)

    cleanup_act = QAction(t('ui_ccc2a98d1bab', "Удаление пустых директорий…"), host)
    cleanup_act.setStatusTip(
        t('ui_99a9f078fda8', "Найти и удалить пустые папки внутри отслеживаемых корней")
    )
    cleanup_act.triggered.connect(host._cleanup_empty_dirs)
    tools_menu.addAction(cleanup_act)

    tools_menu.addSeparator()
    cache_act = QAction(t('ui_bbfe58414003', "Очистить кэш миниатюр…"), host)
    cache_act.setStatusTip(t('ui_d63d471adfc1', "Удалить старые миниатюры, если кэш превышает лимит"))
    cache_act.triggered.connect(host._enforce_thumb_cache_limit)
    tools_menu.addAction(cache_act)

    ml_errors_act = QAction(t('ui_e7c125c3cf10', "Ошибки ML-индексации…"), host)
    ml_errors_act.setStatusTip(
        t('ui_97560f5edad1', "Файлы, которые не удалось превратить в ML-векторы, и причины")
    )
    ml_errors_act.triggered.connect(host._open_ml_errors)
    tools_menu.addAction(ml_errors_act)

    tools_menu.addSeparator()
    compress_act = QAction(t('ui_de377f1123b3', "Сжать старые миниатюры (WebP)"), host)
    compress_act.triggered.connect(host._compress_old_thumbs)
    tools_menu.addAction(compress_act)

    tools_menu.addSeparator()
    backup_act = QAction(t('ui_575f9cb05ccd', "Создать бэкап БД сейчас"), host)
    backup_act.setStatusTip(t('ui_83d4e964842a', "Создать резервную копию catalog.db и similarity.db"))
    backup_act.triggered.connect(host._backup_now)
    tools_menu.addAction(backup_act)

    restore_act = QAction(t('ui_dffdb9ce0e31', "Восстановить из бэкапа…"), host)
    restore_act.setStatusTip(t('ui_f454f4baed65', "Восстановить БД из файла бэкапа (требуется перезапуск)"))
    restore_act.triggered.connect(host._restore_backup)
    tools_menu.addAction(restore_act)

    # --- Менеджер папок ---
    fm_act = QAction(t('ui_ad28088187da', "Менеджер папок…"), host)
    fm_act.setStatusTip(t('ui_a8b68a94889f', "Режимы сканирования папок (как в Picasa Folder Manager)"))
    fm_act.triggered.connect(host._open_folder_manager)
    service_menu.addAction(fm_act)

    # --- Менеджер тегов ---
    tags_act = QAction(t('ui_ea52fbd7834b', "Менеджер тегов…"), host)
    tags_act.setStatusTip(t('ui_4821d072a119', "Управление тегами (создание, переименование, удаление)"))
    tags_act.triggered.connect(host._tags_or_tag_manager)
    service_menu.addAction(tags_act)
    host._tag_manager_act = tags_act

    help_menu = bar.addMenu(t("menu_help", "Справка"))
    about_act = QAction(t('ui_3da0b9ef719f', "О программе"), host)
    about_act.triggered.connect(host._show_about)
    help_menu.addAction(about_act)
