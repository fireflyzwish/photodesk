"""Константы групп типов файлов для отображения в библиотеке."""

from app.imaging import IMAGE_EXTS

# группы типов файлов: подпись -> список расширений
FILE_TYPE_GROUPS = {
    "Изображения": sorted(IMAGE_EXTS),
    "Видео": [".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv"],
    "Документы": [
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".odt", ".ods", ".odp", ".txt", ".rtf",
    ],
}

ALL_FILE_EXTS = {ext for exts in FILE_TYPE_GROUPS.values() for ext in exts}
