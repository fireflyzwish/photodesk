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

        # Разрезаем компонент на компактные кластеры не больше MAX_GROUP_SIZE,
        # сохраняя всех участников. Обход в ширину от самого связного эталона
        # даёт связные куски (в длинной цепочке A~B~C~D не склеиваем далёкие
        # вершины, но и не теряем хвосты). «Осиротевшие» вершины (у которых
        # все соседи уже разошлись по предыдущим кускам) добираются в группы
        # по степени/оценке, чтобы ни одно фото компонента не пропало.
        unassigned = set(comp)
        while unassigned:
            start = max(
                unassigned,
                key=lambda v: (
                    sum(1 for w in adj[v] if w in unassigned),
                    sum(adj[v][w] for w in adj[v] if w in unassigned),
                    v,
                ),
            )
            # Если у самой связной вершины нет рёбер внутри unassigned, значит
            # оставшиеся вершины изолированы друг от друга (типичный «звёздный»
            # хаб уже ушёл в предыдущие куски). Раскладываем их в группы сразу,
            # без квадратичного max на каждую вершину.
            if not any(w in unassigned for w in adj[start]):
                rest = [start, *(v for v in unassigned if v != start)]
                unassigned.clear()
                while len(rest) >= 2:
                    if len(rest) <= MAX_GROUP_SIZE:
                        groups.append(rest)
                        break
                    take = MAX_GROUP_SIZE
                    if len(rest) - take == 1:
                        # не оставляем группу из одного участника
                        take -= 1
                    groups.append(rest[:take])
                    rest = rest[take:]
                break
            group = [start]
            unassigned.remove(start)
            while len(group) < MAX_GROUP_SIZE and unassigned:
                frontier = {
                    w for v in group for w in adj[v]
                    if w in unassigned
                }
                if frontier:
                    nxt = max(
                        frontier,
                        key=lambda w: (
                            max(adj[w].get(v, 0.0) for v in group),
                            sum(adj[w].get(v, 0.0) for v in group),
                            w,
                        ),
                    )
                else:
                    # связная часть компонента уже в группе; остались
                    # вершины, связанные с ней только через занятых соседей
                    nxt = max(
                        unassigned,
                        key=lambda w: (
                            sum(1 for x in adj[w] if x in unassigned),
                            w,
                        ),
                    )
                group.append(nxt)
                unassigned.remove(nxt)
            groups.append(group)

    # Фильтруем группы с 1 участником (не дубликаты)
    groups = [g for g in groups if len(g) >= 2]
    # Сортируем по размеру группы (по убыванию)
    groups.sort(key=len, reverse=True)
    return groups
