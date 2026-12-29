"""ANN-бэкенды для поиска кандидатов по семантическим эмбеддингам.

Поддерживаются hnswlib, FAISS и встроенный LSH (fallback без зависимостей).
Возвращаются пары путей — top-K соседей для каждого вектора, без обрезки
«по лимиту кандидатов», которая раньше теряла часть похожих фото.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict

import numpy as np

logger = logging.getLogger(__name__)

BACKENDS = ("hnsw", "faiss", "lsh")
DEFAULT_BACKEND = "hnsw"
DEFAULT_K = 16

# Кэш построенных ANN-кандидатов между вызовами поиска.
#
# Раньше `topk_pairs` пересчитывала индекс заново на КАЖДЫЙ запуск поиска:
# на 100k векторов — до секунды на построение HNSW/LSH, хотя состав векторов
# мог не меняться вообще. Ключ кэша включает модель/пространство/бэкенд/k/dim
# и подпись множества (path, mtime) — поэтому кэш валиден, пока набор
# векторов не изменился, и инвалидируется сам при смене версии или составе.
# В процессе храним немного записей (LRU): результаты поиска — это set пар.
_ANN_CACHE: OrderedDict = OrderedDict()
_ANN_CACHE_MAX = 4
_ANN_LOCK = threading.Lock()


def available_backends() -> list[str]:
    out = ["lsh"]
    try:
        import hnswlib  # noqa: F401

        out.insert(0, "hnsw")
    except Exception:
        pass
    try:
        import faiss  # noqa: F401

        out.insert(0, "faiss")
    except Exception:
        pass
    return out


def _matrix(paths: list[str], loader, dim: int | None = None, chunk: int = 4096) -> np.ndarray:
    """Плотная матрица фиксированной размерности.

    Часть записей в photo_semantic может не иметь эмбеддинга (embedding NULL):
    loader возвращает None или вектор другой длины. np.asarray со смешанной
    длиной падал ValueError и поиск завершался как «прерванный».
    """
    if dim is None:
        from app.semantic import EMBEDDING_DIM

        dim = EMBEDDING_DIM
    matrix = np.zeros((len(paths), dim), dtype=np.float32)
    for start in range(0, len(paths), chunk):
        for i, p in enumerate(paths[start:start + chunk], start):
            v = loader(p)
            if v is None:
                continue
            arr = np.asarray(v, dtype=np.float32).ravel()
            size = min(dim, arr.size)
            if size:
                matrix[i, :size] = arr[:size]
    return matrix


def topk_pairs(
    paths: list[str],
    loader,
    backend: str = DEFAULT_BACKEND,
    k: int = DEFAULT_K,
    dim: int | None = None,
    cache_key: tuple | None = None,
) -> set[tuple[str, str]]:
    """Кандидаты: для каждого фото K ближайших по косинусу.

    ``cache_key`` (model, space, backend, k, dim, подпись path+mtime) —
    если передан, результат переиспользуется между вызовами поиска, пока
    состав векторов не изменился; иначе кэш промахивается и индекс
    перестраивается. Без ключа поведение прежнее — без кэша.
    """
    if cache_key is not None:
        with _ANN_LOCK:
            if cache_key in _ANN_CACHE:
                _ANN_CACHE.move_to_end(cache_key)
                logger.debug("ANN-кэш попадание: %d путей", len(paths))
                return _ANN_CACHE[cache_key]
    pairs = _topk_pairs_uncached(paths, loader, backend, k, dim)
    if cache_key is not None:
        with _ANN_LOCK:
            _ANN_CACHE[cache_key] = pairs
            _ANN_CACHE.move_to_end(cache_key)
            while len(_ANN_CACHE) > _ANN_CACHE_MAX:
                _ANN_CACHE.popitem(last=False)
    return pairs


def _topk_pairs_uncached(
    paths: list[str],
    loader,
    backend: str = DEFAULT_BACKEND,
    k: int = DEFAULT_K,
    dim: int | None = None,
) -> set[tuple[str, str]]:
    """Реальный построение ANN-индекса (без кэша)."""
    n = len(paths)
    if n < 2:
        return set()
    matrix = _matrix(paths, loader, dim=dim)
    dim = int(matrix.shape[1])
    valid = np.flatnonzero(np.linalg.norm(matrix, axis=1) > 0)
    if len(valid) < 2:
        return set()
    work = matrix[valid]
    pairs: set[tuple[str, str]] = set()

    if backend == "hnsw":
        try:
            import hnswlib

            index = hnswlib.Index(space="cosine", dim=dim)
            index.init_index(max_elements=len(work), ef_construction=200, M=16)
            index.add_items(work, np.arange(len(work), dtype=np.int64))
            index.set_ef(200)
            labels, _ = index.knn_query(work, k=min(k + 1, len(work)))
            for row, neighbours in enumerate(labels):
                for label in neighbours:
                    j = int(label)
                    if j == row or j < 0:
                        continue
                    a, b = paths[int(valid[row])], paths[int(valid[j])]
                    pairs.add((a, b) if a < b else (b, a))
            return pairs
        except Exception:
            logger.warning("HNSW недоступен, пробуем FAISS", exc_info=True)

    if backend in ("faiss", "hnsw"):
        try:
            import faiss

            faiss.normalize_L2(work)
            index = faiss.IndexHNSWFlat(dim, 32)
            index.hnsw.efConstruction = 200
            index.add(work)
            index.hnsw.efSearch = 200
            _, labels = index.search(work, min(k + 1, len(work)))
            for row, neighbours in enumerate(labels):
                for label in neighbours:
                    j = int(label)
                    if j == row or j < 0:
                        continue
                    a, b = paths[int(valid[row])], paths[int(valid[j])]
                    pairs.add((a, b) if a < b else (b, a))
            return pairs
        except Exception:
            logger.warning("FAISS недоступен, используется LSH", exc_info=True)

    from app.ann import ann_candidates

    return ann_candidates({paths[int(i)]: work[n] for n, i in enumerate(valid)})
