"""Вспомогательные чистые функции для поиска дубликатов."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

# Общий лимит пар, уходящих в верификацию/частичный кэш; настраивается
# ключом duplicates/max_verify_pairs. Исторически жил в duplicate_search.py
# и реэкспортируется оттуда.
DEFAULT_MAX_VERIFY_PAIRS = 550_000
# Число ближайших соседей (ANN) на этапе А; ключ duplicates/knn_k.
DEFAULT_KNN_K = 30


def pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def fill_missing_dimensions(catalog, info: dict[str, dict], paths: list[str]) -> int:
    """Догрузить разрешение для фото, у которых оно не записано в каталоге.

    Старые записи и группы из кэша могут приходить без width/height; читаем
    только заголовок файла (без полной декодировки) и сохраняем результат.
    """
    filled = 0
    for path in paths:
        row = info.get(path)
        if row is None or row.get("width"):
            continue
        try:
            from PIL import Image

            with Image.open(path) as image:
                width, height = image.size
        except Exception:
            try:
                from PySide6.QtGui import QImageReader

                size = QImageReader(path).size()
                if not size.isValid():
                    continue
                width, height = size.width(), size.height()
            except Exception:
                logger.debug("не удалось прочитать разрешение: %s", path, exc_info=True)
                continue
        row["width"] = width
        row["height"] = height
        try:
            catalog.update_photo_dimensions(path, width, height)
        except Exception:
            logger.debug("не удалось сохранить разрешение: %s", path, exc_info=True)
        filled += 1
    return filled


def group_folder_label(paths: list[str], info: dict) -> str:
    """Подпись папок группы дубликатов (a ↔ b · +N).

    Чистая функция без Qt и catalog: можно использовать в тестах и минимать
    duplicates.py.
    """
    folders = sorted({info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths})
    if not folders:
        return "Неизвестно"
    if len(folders) == 1:
        return os.path.basename(folders[0]) or folders[0]
    common = os.path.commonpath([f for f in folders if f]) or ""
    parts = []
    for f in folders:
        rel = os.path.relpath(f, common) if common else f
        parts.append(os.path.basename(f) if rel == "." else rel)
    label = f"{parts[0]} ↔ {parts[1]}"
    if len(parts) > 2:
        label += f" · +{len(parts) - 2}"
    return label


def plural_folders(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "папка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "папки"
    return "папок"


def plural_files(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "файл"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "файла"
    return "файлов"


def _format_eta(seconds: float) -> str:
    if seconds < 60:
        return f"{max(1, int(seconds))} с"
    if seconds < 3600:
        return f"{int(seconds // 60)} мин"
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"


def _exif_dt(path: str) -> float:
    from app.perceptual import _exif_dt as ed
    return ed(path)
