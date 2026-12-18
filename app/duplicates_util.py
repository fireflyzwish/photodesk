"""Вспомогательные чистые функции для поиска дубликатов."""

from __future__ import annotations

import logging
import os
from collections import defaultdict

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
    return ed(path)# Максимальный размер группы дубликатов: связный компонент из top-K рёбер
# может вырасти до десятков тысяч фото; реальные дубликаты — компактные
# кластеры, поэтому компонент режется на куски не больше этого размера.
MAX_GROUP_SIZE = 12


def cluster_verified_pairs(verified_pairs: list[tuple[str, str, float, dict]]) -> list[list[str]]:
    """Кластеризация подтверждённых пар в компактные группы.

    Связный компонент разрезается на куски не больше MAX_GROUP_SIZE:
    top-K рёбра легко связывают десятки тысяч фото в один «дубликат».
    Внутри куска сначала идёт эталон, затем соседи по убыванию оценки.
    """
    adj: dict[str, dict[str, float]] = defaultdict(dict)
    for a, b, score, _meta in verified_pairs:
        adj[a][b] = score
        adj[b][a] = score

    groups: list[list[str]] = []
    seen: set[str] = set()

    # Сортируем вершины по степени (количеству связей)
    vertices = sorted(adj.keys(), key=lambda v: len(adj[v]), reverse=True)

    for start in vertices:
        if start in seen:
            continue
        # BFS компонента
        comp: list[str] = []
        stack = [start]
        seen.add(start)
        while stack:
            v = stack.pop()
            comp.append(v)
            for w in adj[v]:
                if w not in seen:
                    seen.add(w)
                    stack.append(w)

        # Разрезаем компонент на компактные кластеры вокруг эталонов:
        # полный BFS давал бы один «дубликат» на 97 тыс. файлов.
        unassigned = set(comp)
        while unassigned:
            center = max(
                unassigned,
                key=lambda v: sum(1 for w in adj[v] if w in unassigned),
            )
            ranked = sorted(
                (w for w in unassigned if w != center),
                key=lambda w: adj[center].get(w, 0.0),
                reverse=True,
            )
            members = [center] + ranked[:MAX_GROUP_SIZE - 1]
            groups.append(members)
            unassigned.difference_update(members)

    # Фильтруем группы с 1 участником (не дубликаты)
    groups = [g for g in groups if len(g) >= 2]
    # Сортируем по размеру группы (по убыванию)
    groups.sort(key=len, reverse=True)
    return groups
