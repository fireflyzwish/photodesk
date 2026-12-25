"""Константы групп типов файлов для отображения в библиотеке."""

from app.imaging import IMAGE_EXTS, VIDEO_EXTS

# Только фото и видео; документы в библиотеке не поддерживаются.
FILE_TYPE_GROUPS = {
    "Изображения": sorted(IMAGE_EXTS),
    "Видео": sorted(VIDEO_EXTS),
}

ALL_FILE_EXTS = {ext for exts in FILE_TYPE_GROUPS.values() for ext in exts}
