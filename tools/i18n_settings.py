#!/usr/bin/env python3
"""Однократная миграция строк диалога настроек на каталоги i18n.

Запуск: .venv/bin/python tools/i18n_settings.py
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# key, русский текст, английский перевод
STRINGS = [
    ("settings_title", "Настройки", "Settings"),
    ("language", "Язык:", "Language:"),
    ("data_dir_tip", "Папка для хранения базы данных и кэша миниатюр", "Folder for the database and thumbnail cache"),
    ("browse", "Обзор…", "Browse…"),
    ("data_dir", "Папка данных:", "Data folder:"),
    ("data_dir_msg", "Папка данных", "Data folder"),
    ("general", "Общие", "General"),
    ("theme_dark", "Тёмная", "Dark"),
    ("theme_light", "Светлая", "Light"),
    ("theme", "Тема:", "Theme:"),
    ("startup_start", "Стартовая страница", "Start page"),
    ("startup_last", "Последняя открытая папка", "Last opened folder"),
    ("startup", "Стартовая страница:", "Startup page:"),
    ("thumb_size", "Размер эскизов:", "Thumbnail size:"),
    ("sort_photos", "Сортировка фото:", "Photo sort:"),
    ("sort_folders", "Сортировка папок:", "Folder sort:"),
    ("folder_order", "Порядок для папок:", "Folder order:"),
    ("file_order", "Порядок для файлов:", "File order:"),
    ("view", "Вид", "View"),
    ("files_info", "Отметьте типы файлов, которые нужно показывать в библиотеке.", "Select the file types to show in the library."),
    ("file_types", "Типы файлов", "File types"),
    ("maintenance", "Автообслуживание", "Maintenance"),
    ("scan_on_start", "Сканировать при запуске", "Scan on startup"),
    ("scan_delay", "Задержка старта (с):", "Startup delay (s):"),
    ("periodic_scan", "Периодическое сканирование", "Periodic scan"),
    ("scan_interval", "Интервал (мин):", "Interval (min):"),
    ("auto_optimize_days", "Автоматически оптимизировать базу каждые", "Automatically optimize database every"),
    ("days", "дней", "days"),
    ("period", "Период:", "Period:"),
    ("hashing", "Хеширование", "Hashing"),
    ("hash_background", "Фоновое хеширование", "Background hashing"),
    ("hash_only_new", "Только новые или изменённые", "Only new or changed"),
    ("rehash_all", "Перехешировать всё", "Rehash everything"),
    ("duplicate_search", "Поиск дубликатов", "Duplicate search"),
    ("alg_hnsw", "HNSW (рекомендуется)", "HNSW (recommended)"),
    ("alg_lsh", "LSH (без зависимостей)", "LSH (no dependencies)"),
    ("feat_opencv", "OpenCV-дескриптор (по умолчанию)", "OpenCV descriptor (default)"),
    ("view_normal", "Обычный просмотр", "Normal view"),
    ("view_compare", "Сравнение с эталоном", "Compare with reference"),
    ("algorithm", "Алгоритм:", "Algorithm:"),
    ("features", "Признаки:", "Features:"),
    ("threshold_tip", "Порог при поиске; ползунок в результатах фильтрует по реальной оценке", "Search threshold; the results slider filters by the real score"),
    ("threshold", "Порог поиска:", "Search threshold:"),
    ("dup_view", "Просмотр дубликатов:", "Duplicate view:"),
    ("neighbors", "Соседей:", "Neighbors:"),
    ("unlimited", "без ограничения", "unlimited"),
    ("verify_pairs", "Пар на проверку:", "Pairs to verify:"),
    ("ml_section", "Нейро-поиск (DINOv2)", "Neural search (DINOv2)"),
    ("ml_index_all", "Индексировать все фото через DINOv2", "Index all photos with DINOv2"),
    ("batch_size", "Размер батча:", "Batch size:"),
    ("cpu_threads", "Потоки CPU:", "CPU threads:"),
    ("rebuild_ml", "Перестроить ML-индекс", "Rebuild ML index"),
    ("rebuild_ml_tip", "Удалить все DINOv2-векторы и вычислить их заново (в фоне, несколько часов)", "Delete all DINOv2 vectors and recompute them (background, several hours)"),
    ("actions", "Действия", "Actions"),
    ("update_db", "Обновить базу", "Update database"),
    ("full_scan_tip", "Полное сканирование всех отслеживаемых папок", "Full scan of all watched folders"),
    ("optimize_db", "Оптимизация базы…", "Optimize database…"),
    ("extra", "Дополнительно", "Advanced"),
    ("reset_dups", "Сбросить результаты поиска дубликатов…", "Reset duplicate search results…"),
    ("reset_dups_tip", "Удалить все сохранённые группы точных и похожих дубликатов из кэша базы данных. Поиск придётся запускать заново.", "Remove all cached exact and similar duplicate groups. You will need to run the search again."),
    ("database", "База данных", "Database"),
    ("clear_cache", "Очистить кэш", "Clear cache"),
    ("clear_cache_tip", "Удалить все файлы кэша миниатюр", "Delete all thumbnail cache files"),
    ("cache_what", "Что кэшировать", "What to cache"),
    ("cache_video_preview", "Кэшировать превью видео", "Cache video previews"),
    ("cache_image_preview", "Кэшировать превью изображений", "Cache image previews"),
    ("cache_scope", "Область предзагрузки и лимиты", "Prefetch scope and limits"),
    ("prefetch_scope_current", "Только текущая папка", "Current folder only"),
    ("prefetch_scope_count", "Заданное количество", "Fixed count"),
    ("prefetch_count", "Количество:", "Count:"),
    ("thumb_budget", "Бюджет миниатюр в RAM (МБ):", "Thumbnail RAM budget (MB):"),
    ("feature_cache", "Макс. кэш признаков (ГБ):", "Max feature cache (GB):"),
    ("video_preview", "Превью видео", "Video previews"),
    ("video_preview_pct", "Превью видео (%):", "Video preview (%):"),
    ("refresh_video_previews", "Обновить превью видео", "Refresh video previews"),
    ("cache_tab", "Кэш", "Cache"),
    ("cancel", "Отмена", "Cancel"),
    ("small", "Маленькие", "Small"),
    ("medium", "Средние", "Medium"),
    ("large", "Большие", "Large"),
    ("huge", "Огромные", "Huge"),
    ("by_name", "По имени", "By name"),
    ("by_date", "По дате", "By date"),
    ("by_size", "По размеру", "By size"),
    ("by_count", "По количеству", "By count"),
    ("ascending", "По возрастанию", "Ascending"),
    ("descending", "По убыванию", "Descending"),
    ("select_all", "Выделить всё", "Select all"),
    ("db_update_title", "Обновление базы", "Database update"),
    ("db_optimize_title", "Оптимизация базы данных", "Database optimization"),
    ("dups_reset_title", "Сброс кэша дубликатов", "Reset duplicate cache"),
    ("video_refresh_title", "Обновление превью видео", "Refresh video previews"),
    ("restart_hint", "Перезапустите приложение для применения.", "Restart the application to apply."),
]


def main() -> None:
    ru = {key: value for key, value, _ in STRINGS}
    en = {key: translation for key, _, translation in STRINGS}
    out = ROOT / "app" / "translations"
    out.mkdir(parents=True, exist_ok=True)
    (out / "ru.json").write_text(
        json.dumps(ru, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out / "en.json").write_text(
        json.dumps(en, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    source = ROOT / "app" / "ui" / "settings_dialog.py"
    text = source.read_text(encoding="utf-8")
    tree = ast.parse(text)
    by_value = {value: key for key, value, _ in STRINGS}
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    edits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        # строки внутри f-строки править опасно — их текст перемешан с кодом
        if isinstance(parents.get(node), ast.JoinedStr):
            continue
        key = by_value.get(node.value)
        if not key or node.lineno <= 12:  # пропускаем модульный докстринг
            continue
        edits.append((node.lineno, node.col_offset, node.end_lineno, node.end_col_offset, key))
    lines = source.read_bytes().splitlines(keepends=True)
    for start_line, start_col, end_line, end_col, key in sorted(edits, reverse=True):
        value = next(v for k, v, _ in STRINGS if k == key)
        replacement = f't("{key}", "{value}")'.encode()
        if start_line == end_line:
            line = lines[start_line - 1]
            lines[start_line - 1] = line[:start_col] + replacement + line[end_col:]
        else:
            # неявная конкатенация строк: заменяем весь диапазон одной строкой
            indent = lines[start_line - 1][:start_col]
            lines[start_line - 1:end_line] = [indent + replacement + b"\n"]
    data = b"".join(lines)
    text = data.decode("utf-8")
    if "from app.i18n import t" not in text:
        text = text.replace("from app import scan_settings, theme",
                            "from app import scan_settings, theme\nfrom app.i18n import t", 1)
    source.write_text(text, encoding="utf-8")
    print(f"Мигрировано строк: {len(edits)}")


if __name__ == "__main__":
    main()
