"""Обёртка над FAISS (T5.4). Зависимости опциональны."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

try:
    import faiss
    import numpy as np
    _FAISS_AVAILABLE = True
except Exception:
    faiss = None
    np = None
    _FAISS_AVAILABLE = False


class VectorIndex:
    def __init__(self, dim: int = 512, index_type: str = "flat"):
        self.dim = dim
        self._index = None
        self._ids: list[str] = []
        if _FAISS_AVAILABLE:
            try:
                if index_type == "hnsw":
                    self._index = faiss.IndexHNSWFlat(dim, 32)
                else:
                    self._index = faiss.IndexFlatIP(dim)
            except Exception:
                logger.debug("FAISS init failed", exc_info=True)
                self._index = None

    @staticmethod
    def is_available() -> bool:
        return _FAISS_AVAILABLE

    def add(self, ids: list[str], vectors):
        if not _FAISS_AVAILABLE or self._index is None:
            return
        import numpy as np
        arr = np.asarray(vectors, dtype="float32")
        self._index.add(arr)
        self._ids.extend(ids)

    def search(self, vector, k: int = 10) -> list[tuple[str, float]]:
        if not _FAISS_AVAILABLE or self._index is None or self._index.ntotal == 0:
            return []
        import numpy as np
        q = np.asarray(vector, dtype="float32").reshape(1, -1)
        distances, indices = self._index.search(q, k)
        out = []
        for idx, score in zip(indices[0].tolist(), distances[0].tolist(), strict=False):
            if 0 <= idx < len(self._ids):
                out.append((self._ids[idx], float(score)))
        return out

    def save(self, path: str):
        if not _FAISS_AVAILABLE or self._index is None:
            return
        import json
        faiss.write_index(self._index, path)
        ids_path = path + ".ids.json"
        with open(ids_path, "w", encoding="utf-8") as f:
            json.dump(self._ids, f)

    def load(self, path: str):
        if not _FAISS_AVAILABLE:
            return
        import json
        import os
        if not os.path.exists(path):
            return
        self._index = faiss.read_index(path)
        ids_path = path + ".ids.json"
        if os.path.exists(ids_path):
            with open(ids_path, encoding="utf-8") as f:
                self._ids = json.load(f)