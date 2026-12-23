"""Перцептивное хеширование (pHash) и временная кластеризация burst-серий.

pHash строится на DCT (дискретное косинусное преобразование) уменьшенного
изображения — устойчив к ресайзу, слабому сжатию и незначительным правкам,
в отличие от dHash (разностный хеш), который ломается при повороте/кадрировании.

Также есть функции группировки фото по временным окнам (burst shots:
снимки, сделанные в интервале < 30 секунд) — такие пары подаются на
семантический анализ с повышенным приоритетом.
"""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# Размер pHash-блока (8×8 после DCT → 64 бита). Можно увеличить до 16×16 для
# более тонкой дифференциации, но 8×8 оптимально по скорости/точности.
PHASH_SIZE = 8
# Порог расстояния Хэмминга для pHash-кандидатов (≤ 8 бит из 64 ≈ похожие).
PHASH_TOLERANCE = 8
# Временное окно burst-серии (секунд). Фото, снятые в этом интервале,
# рассматриваются как потенциальные дубли / варианты одной сцены.
BURST_WINDOW_S = 30


def _exif_dt(path: str) -> float:
    """Время съёмки из EXIF (unix-секунды), fallback — mtime файла."""
    try:
        from PIL import Image

        with Image.open(path) as im:
            exif = im.getexif()
            # Tag 36867 = DateTimeOriginal, 306 = DateTime
            dt_str = exif.get(36867) or exif.get(306)
            if dt_str:
                # EXIF формат: "YYYY:MM:DD HH:MM:SS"
                t = time.strptime(str(dt_str)[:19], "%Y:%m:%d %H:%M:%S")
                return time.mktime(t)
    except Exception:
        pass
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def compute_phash(path: str, size: int = PHASH_SIZE) -> str | None:
    """Вычисляет 64-битный pHash изображения в виде hex-строки.

    Алгоритм:
      1. Открываем в градациях серого, ресайз до (size+1)×(size+1).
      2. DCT → берём верхне-левый блок size×к (исключаем постоянную составляющую).
      3. Медиана коэффициентов → порог, каждый коэффициент → бит.
    """
    try:
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is None:
            return None
        # Ресайз с интерполяцией LANCZOS для стабильности
        resized = cv2.resize(img, (size + 1, size + 1), interpolation=cv2.INTER_LANCZOS4)
        dct = cv2.dct(np.float32(resized))
        # Верхне-левый блок без первого коэффициента (DC component)
        dct_block = dct[1 : size + 1, 1 : size + 1]
        median = np.median(dct_block)
        bits = (dct_block > median).astype(np.uint8)
        flat = bits.flatten()
        # Собираем биты в hex
        hex_str = "".join(
            f"{int(''.join(str(b) for b in flat[i : i + 4]), 2):x}"
            for i in range(0, len(flat), 4)
        )
        return hex_str
    except Exception:
        logger.debug("swallowed exception", exc_info=True)
        return None


def hamming_distance_hex(a: str, b: str) -> int:
    """Расстояние Хэмминга между двумя hex-хэшами одинаковой длины."""
    if len(a) != len(b):
        return 64
    try:
        x = int(a, 16) ^ int(b, 16)
        return x.bit_count()
    except ValueError:
        return 64


def group_by_time_window(
    items: list[tuple[str, float]], window_s: float = BURST_WINDOW_S
) -> list[list[str]]:
    """Группирует пути фото по временным окнам (burst-серии).

    items — [(path, timestamp_unix)]. Возвращает списки путей, попавших в
    одно окно. Фото без метки (0) не попадают в группы.
    """
    timed = [(p, t) for p, t in items if t > 0]
    timed.sort(key=lambda x: x[1])
    groups: list[list[str]] = []
    current: list[str] = []
    window_start: float | None = None

    for path, ts in timed:
        if window_start is None:
            current = [path]
            window_start = ts
        elif ts - window_start <= window_s:
            current.append(path)
        else:
            if len(current) >= 2:
                groups.append(current)
            current = [path]
            window_start = ts
    if len(current) >= 2:
        groups.append(current)
    return groups


def burst_candidate_pairs(
    items: list[tuple[str, float]], window_s: float = BURST_WINDOW_S,
    max_group: int = 500,
) -> set[tuple[str, str]]:
    """Все пары внутри burst-окон (каждая пара — кортеж (a, b), a < b).

    `max_group` ограничивает размер одного окна: если у тысяч файлов нет
    EXIF и время одинаковое, наивный обход дал бы миллиарды пар.
    """
    pairs: set[tuple[str, str]] = set()
    for group in group_by_time_window(items, window_s):
        if len(group) > max_group:
            group = group[:max_group]
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                pairs.add((a, b) if a < b else (b, a))
    return pairs


def phash_candidate_pairs_numpy(
    phashes: dict[str, str], tolerance: int = PHASH_TOLERANCE,
    max_pairs: int = 3_000_000,
) -> set[tuple[str, str]]:
    """Векторизованный поиск пар с расстоянием Хэмминга ≤ tolerance.

    На 900k хешей чисто-Python бакетинг делает ~1,6 млрд сравнений. Здесь
    сравнение идёт numpy: XOR uint64 + bitwise_count внутри бакета по
    старшему байту хеша. Ограничение на пары не даёт съесть память.
    """
    if len(phashes) < 2:
        return set()
    paths = list(phashes)
    values = np.array([int(h, 16) for h in phashes.values()], dtype=np.uint64)
    top = values >> np.uint64(56)
    order = np.argsort(top, kind="stable")
    sorted_top = top[order]
    bounds = np.flatnonzero(np.diff(sorted_top)) + 1
    starts = np.concatenate(([0], bounds))
    ends = np.concatenate((bounds, [len(order)]))

    result: set[tuple[str, str]] = set()
    budget = max(1, max_pairs // max(1, len(starts)))
    for s, e in zip(starts, ends, strict=False):
        members = order[s:e]
        if len(members) < 2:
            continue
        x = values[members]
        a, b = np.triu_indices(len(x), 1)
        if len(a) > budget:
            step = max(1, len(a) // budget)
            a, b = a[::step][:budget], b[::step][:budget]
        dist = np.bitwise_count(x[a] ^ x[b]).astype(np.uint8)
        keep = dist <= tolerance
        for i, j in zip(a[keep], b[keep], strict=False):
            pa, pb = paths[int(members[i])], paths[int(members[j])]
            result.add((pa, pb) if pa < pb else (pb, pa))
        if len(result) >= max_pairs:
            break
    return result


def phash_candidate_pairs(
    phashes: dict[str, str], tolerance: int = PHASH_TOLERANCE
) -> set[tuple[str, str]]:
    """Пары файлов с pHash-расстоянием ≤ tolerance.

    phashes — {path: hex_hash}. Используется bucketing по первым символам hex
    для ускорения на больших базах (кандидаты только внутри одного bucket).
    Для небольших коллекций (< 500 фото) бакетинг отключается — сравниваются все пары.
    """
    n = len(phashes)
    # На малых выборках бакетинг не нужен и может терять пары (разные префиксы)
    if n < 500:
        pairs: set[tuple[str, str]] = set()
        items = list(phashes.items())
        for i in range(len(items)):
            a, ha = items[i]
            for j in range(i + 1, len(items)):
                b, hb = items[j]
                if hamming_distance_hex(ha, hb) <= tolerance:
                    pairs.add((a, b) if a < b else (b, a))
        return pairs

    # Bucketing: файлы с похожим хешем скорее всего имеют одинаковые первые N символов hex
    buckets: dict[str, list[str]] = defaultdict(list)
    prefix_len = 2  # 8 бит — достаточно для грубого фильтра
    for path, h in phashes.items():
        buckets[h[:prefix_len]].append(path)

    pairs: set[tuple[str, str]] = set()
    for bucket_paths in buckets.values():
        for i in range(len(bucket_paths)):
            for j in range(i + 1, len(bucket_paths)):
                a, b = bucket_paths[i], bucket_paths[j]
                if hamming_distance_hex(phashes[a], phashes[b]) <= tolerance:
                    pairs.add((a, b) if a < b else (b, a))
    return pairs
