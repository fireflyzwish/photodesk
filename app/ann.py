"""Приближённый поиск кандидатов по семантическим эмбеддингам (LSH на случайных проекциях).

Без внешних зависимостей: только numpy + BLAS. Идея — знаковые случайные
проекции: для двух векторов с косинусным сходством ≥0.85 бит проекции совпадает
с вероятностью ≈1 − θ/π ≈ 0.82. Разбивая 96-битный код на 12 полос по 8 бит,
получаем полноту ≈1 − (1 − 0.82^8)^12 ≈ 0.97 при числе кандидатов на 2–3
порядка меньше полного перебора.
"""

from __future__ import annotations

import logging
import os

import numpy as np

logger = logging.getLogger(__name__)


def _env_limit(name: str, default: int) -> int:
    """0 = без ограничения (пользователь готов ждать и выделять память)."""
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default

# Больше бит на полосу = меньше размер бакета. Реальные эмбеддинги сильно
# кластеризованы, поэтому 8-битные полосы давали гигантские бакеты и 18 ГБ RSS.
DEFAULT_BANDS = 16
DEFAULT_BITS = 8
DEFAULT_SEED = 42
# Жёсткие предохранители: память не должна расти пропорционально n².
# Замер на 20k реальных эмбеддингов: 2 млн кандидатов за ~2 с, 532 МБ RSS.
# Лимит по умолчанию 20 млн: на 860 тыс. эмбеддингов его не хватает, поэтому
# рабочий запуск поднимает PHOTODESK_ANN_MAX_PAIRS до 40 млн через окружение.
# Не делаем 40 млн значением по умолчанию: в тестах это приводит к сбою
# malloc при выгрузке процесса.
DEFAULT_MAX_PAIRS = _env_limit("PHOTODESK_ANN_MAX_PAIRS", 20_000_000)
DEFAULT_MAX_BUCKET = _env_limit("PHOTODESK_ANN_MAX_BUCKET", 16384)


def ann_candidates(
    embeddings: dict[str, np.ndarray] | None = None,
    *,
    paths: list[str] | None = None,
    loader=None,
    bands: int = DEFAULT_BANDS,
    bits: int = DEFAULT_BITS,
    seed: int = DEFAULT_SEED,
    max_pairs: int = DEFAULT_MAX_PAIRS,
    max_bucket: int = DEFAULT_MAX_BUCKET,
    cancel=None,
    progress=None,
) -> set[tuple[str, str]]:
    """Кандидаты на похожесть — пары путей, попавшие в общую LSH-полосу.

    Возвращает только КАНДИДАТОВ: точный косинус вызывающая сторона считает
    отдельно. Для малых выборок (<500) дешевле полный перебор — он остаётся
    в вызывающем коде.
    """
    if loader is None and embeddings is None:
        raise ValueError("нужен embeddings или loader")
    emb = embeddings or {}
    if paths is None:
        paths = list(emb)
    n = len(paths)
    if n < 2:
        return set()
    rng = np.random.default_rng(seed)
    # Размерность узнаём у первого НЕ-None вектора: в таблице могут быть
    # строки с embedding=NULL (видео/точные копии/сбой индексации).
    first = None
    first_idx: int | None = None
    for i, p in enumerate(paths):
        v = loader(p) if loader is not None else emb.get(p)
        if v is not None:
            first, first_idx = v, i
            break
    if first is None:
        return set()
    dim = first.shape[0]
    plane = rng.normal(size=(dim, bands * bits)).astype(np.float32)

    codes = np.empty((n, bands * bits), dtype=np.uint8)
    chunk_size = 4096
    for start in range(0, n, chunk_size):
        if cancel is not None and cancel():
            return set()
        batch = paths[start:start + chunk_size]
        valid = []
        for offset, p in enumerate(batch):
            # первый вектор уже загружен для определения размерности
            v = first if (start + offset) == first_idx else (
                loader(p) if loader is not None else emb.get(p)
            )
            if v is not None:
                valid.append((offset, v))
        if not valid:
            continue
        offsets = np.array([o for o, _ in valid])
        matrix = np.stack([v for _, v in valid])
        codes[start + offsets] = (matrix @ plane > 0).astype(np.uint8)

    lows: list[np.ndarray] = []
    highs: list[np.ndarray] = []
    accumulated = 0
    truncated = False
    # Бюджет на полосу: если остановиться после первых N пар, последние
    # полосы никогда не добавят свои True-пары и полнота падает.
    per_band_budget = max(1, max_pairs // bands)
    for band in range(bands):
        if cancel is not None and cancel():
            break
        block = codes[:, band * bits:(band + 1) * bits]
        # Одно целое число на строку: packbits с axis=1 при bits=12 даёт
        # два байта на строку и ломает соответствие с order/bucket.
        packed = block.astype(np.uint32) @ (np.uint32(1) << np.arange(bits, dtype=np.uint32))
        order = np.argsort(packed, kind="stable")
        sorted_keys = packed[order]
        bounds = np.flatnonzero(np.diff(sorted_keys)) + 1
        starts = np.concatenate(([0], bounds))
        ends = np.concatenate((bounds, [n]))
        band_used = 0
        for s, e in zip(starts, ends, strict=False):
            size = int(e - s)
            if size < 2:
                continue
            members = order[s:e]
            if size > max_bucket:
                # Огромный бакет = много почти одинаковых фото. Берём
                # равномерную выборку, иначе C(size,2) съест гигабайты.
                pick = np.unique(np.linspace(0, size - 1, max_bucket).astype(int))
                members = members[pick]
                size = len(members)
            a, b = np.triu_indices(size, 1)
            add = len(a)
            room = min(per_band_budget - band_used, max_pairs - accumulated)
            if add > room:
                # берём равномерно распределённые пары из бакета, а не первые
                step = max(1, add // max(1, room))
                a, b = a[::step][:room], b[::step][:room]
                add = len(a)
                truncated = True
            if add <= 0:
                continue
            lows.append(members[a])
            highs.append(members[b])
            band_used += add
            accumulated += add
            if band_used >= per_band_budget or accumulated >= max_pairs:
                break
        if progress is not None:
            progress(band + 1, bands)

    if truncated:
        logger.warning(
            "ANN: достигнут лимит кандидатов (%d) — результат неполный", max_pairs
        )
    if not lows:
        return set()
    lo = np.concatenate(lows).astype(np.int64)
    hi = np.concatenate(highs).astype(np.int64)
    uniq = np.unique(lo * n + hi)
    lo, hi = uniq // n, uniq % n
    return {(paths[int(i)], paths[int(j)]) for i, j in zip(lo, hi, strict=False)}
