"""Версионированные векторные признаки внешних моделей (DINOv2 и др.).

Отдельная таблица в similarity.db: одна строка на (путь, пространство,
модель, версия). BLOB — float32, dim хранится явно (в старом photo_semantic
размерность была захардкожена 424 при реальном векторе 232).

Сжатие хранилища: новые векторы пишутся как float16 (2 байта на координату,
в 2 раза меньше), старые строки float32 читаются по длине BLOB (dim*4);
`compact_embeddings()` перекодирует старые строки в float16.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

from app.paths import _norm
from app.repositories.base import CatalogBase

_DTYPE_F16 = np.dtype("<f2")
_DTYPE_F32 = np.dtype("<f4")


def pack_embedding(raw, dim: int) -> bytes:
    """Привести входящий вектор (float32-байты/float16-байты/ndarray) к float16 BLOB."""
    if isinstance(raw, np.ndarray):
        vec = np.asarray(raw, dtype=np.float32).reshape(-1)
        if vec.size != dim:
            return vec.astype(_DTYPE_F32).tobytes()
        return vec.astype(_DTYPE_F16).tobytes()
    data = bytes(raw)
    if len(data) == dim * 2:
        return data
    if len(data) % _DTYPE_F32.itemsize != 0:
        return data
    vec = np.frombuffer(data, dtype=_DTYPE_F32)
    if vec.size != dim:
        return data
    return vec.astype(_DTYPE_F16).tobytes()


def unpack_embedding(blob, dim: int, *, copy: bool = True) -> np.ndarray:
    """Декодировать BLOB эмбеддинга в float32 (понимает float16 и старый float32)."""
    if dim > 0 and len(blob) == dim * 2:
        return np.frombuffer(blob, dtype=_DTYPE_F16).astype(np.float32)
    arr = np.frombuffer(blob, dtype=_DTYPE_F32)
    return arr.copy() if copy else arr


class EmbeddingRepositoryMixin(CatalogBase):
    def upsert_embeddings(self, rows: Iterable[tuple]) -> None:
        """row = (path, space, model_id, model_version, dim, mtime, blob)
        или (path, space, model_id, model_version, dim, mtime, size, blob).

        size добавлен (finding 3) для инвалидации кэша по (mtime, size);
        7-элементный формат поддержан для обратной совместимости (size=0).
        Богатый набор форматов blob (float32 байты, float16 байты, ndarray)
        принимается, но в БД всегда сохраняется компактный float16.
        """
        items = []
        for r in rows:
            if len(r) == 8:
                dim = int(r[4])
                items.append((_norm(r[0]), str(r[1]), str(r[2]), str(r[3]),
                              dim, int(r[5] or 0), int(r[6] or 0), pack_embedding(r[7], dim)))
            else:
                dim = int(r[4])
                items.append((_norm(r[0]), str(r[1]), str(r[2]), str(r[3]),
                              dim, int(r[5] or 0), 0, pack_embedding(r[6], dim)))
        if not items:
            return
        conn = self._conn()
        try:
            conn.executemany(
                "INSERT INTO sim.photo_embeddings"
                "(path,space,model_id,model_version,dim,mtime,size,embedding) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(path,space,model_id,model_version) DO UPDATE SET "
                "dim=excluded.dim, mtime=excluded.mtime, size=excluded.size, embedding=excluded.embedding",
                items,
            )
            conn.commit()
        finally:
            conn.close()

    def compact_embeddings(self, batch_size: int = 5000, cancel=None) -> int:
        """Перекодировать старые float32-векторы в float16; вернуть число строк."""
        conn = self._conn()
        converted = 0
        last_rowid = 0
        try:
            while True:
                if cancel is not None and cancel():
                    break
                rows = conn.execute(
                    "SELECT rowid AS rid, dim, embedding FROM sim.photo_embeddings "
                    "WHERE rowid > ? AND length(embedding) = dim * 4 "
                    "ORDER BY rowid LIMIT ?",
                    (last_rowid, int(batch_size)),
                ).fetchall()
                if not rows:
                    break
                updates = []
                for r in rows:
                    raw = r["embedding"]
                    dim = int(r["dim"])
                    vec = np.frombuffer(raw, dtype=_DTYPE_F32)
                    if vec.size != dim:
                        continue
                    updates.append((vec.astype(_DTYPE_F16).tobytes(), r["rid"]))
                if updates:
                    conn.executemany(
                        "UPDATE sim.photo_embeddings SET embedding=? WHERE rowid=?",
                        [(blob, rid) for blob, rid in updates],
                    )
                    conn.commit()
                    converted += len(updates)
                last_rowid = int(rows[-1]["rid"])
            return converted
        finally:
            conn.close()

    def get_embeddings(self, space: str, model_version: str | None = None) -> list[dict]:
        conn = self._conn()
        try:
            sql = ("SELECT path, dim, mtime, embedding FROM sim.photo_embeddings "
                   "WHERE space=?")
            params: list[object] = [space]
            if model_version:
                sql += " AND model_version=?"
                params.append(model_version)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            dim = int(r["dim"])
            vector = unpack_embedding(r["embedding"], dim)
            out.append({
                "path": r["path"],
                "embedding": vector,
                "dim": dim,
                "mtime": int(r["mtime"]),
            })
        return out

    def get_space_embedding(self, path: str, space: str, model_version: str | None = None):
        conn = self._conn()
        try:
            sql = ("SELECT embedding, dim FROM sim.photo_embeddings WHERE path=? AND space=?")
            params: list[object] = [_norm(path), space]
            if model_version:
                sql += " AND model_version=?"
                params.append(model_version)
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return unpack_embedding(row["embedding"], int(row["dim"]))

    def paths_with_embedding(
        self, paths: Iterable[str], space: str, model_version: str | None = None
    ) -> set[str]:
        wanted = [_norm(p) for p in paths]
        if not wanted:
            return set()
        conn = self._conn()
        try:
            found: set[str] = set()
            for start in range(0, len(wanted), 900):
                chunk = wanted[start:start + 900]
                marks = ",".join("?" * len(chunk))
                sql = (f"SELECT path FROM sim.photo_embeddings WHERE space=? "
                       f"AND path IN ({marks})")
                params: list[object] = [space, *chunk]
                if model_version:
                    sql += " AND model_version=?"
                    params.append(model_version)
                found.update(r["path"] for r in conn.execute(sql, params).fetchall())
            return found
        finally:
            conn.close()

    def embedded_paths(self, space: str, model_version: str, dim: int) -> set[str]:
        """Пути с актуальным вектором (только path, без BLOB-ов)."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path FROM sim.photo_embeddings WHERE space=? AND model_version=? AND dim=?",
                (space, model_version, dim),
            ).fetchall()
            return {r["path"] for r in rows}
        finally:
            conn.close()

    def embedding_mtimes(self, space: str, model_version: str, dim: int) -> dict[str, tuple[int, int]]:
        """path → (mtime, size), для которого уже построен актуальный вектор.

        size добавлен (finding 3): перезапись файла на месте с сохранением
        mtime больше не обманывает инвалидацию — differing size триггерит
        переиндексацию.
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, mtime, size FROM sim.photo_embeddings "
                "WHERE space=? AND model_version=? AND dim=?",
                (space, model_version, dim),
            ).fetchall()
            return {r["path"]: (int(r["mtime"] or 0), int(r["size"] or 0)) for r in rows}
        finally:
            conn.close()

    def get_space_items(self, space: str, model_version: str, dim: int) -> list[dict]:
        """Все актуальные вектора пространства (для ANN-поиска).

        Только для живых строк каталога: осиротевшие embeddings удалённых
        файлов не должны участвовать в поиске дубликатов.
        И свежесть на поиске: если каталог уже знает, что файл изменился
        (photos.mtime новее ИЛИ photos.size отличается), старый вектор
        не подхватываем — иначе поиск использует устаревшие признаки до
        прогона ML-индексатора.
        Для старых строк (size=0) обратной совместимости применяется
        только mtime-проверка.
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, mtime, size, embedding FROM sim.photo_embeddings "
                "WHERE space=? AND model_version=? AND dim=? "
                "AND path IN (SELECT path FROM photos) "
                "AND NOT EXISTS (SELECT 1 FROM photos p "
                "               WHERE p.path = sim.photo_embeddings.path "
                "               AND (p.mtime > sim.photo_embeddings.mtime "
                "                    OR (sim.photo_embeddings.size > 0 "
                "                        AND p.size != sim.photo_embeddings.size)))",
                (space, model_version, dim),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "path": r["path"],
                "mtime": int(r["mtime"]),
                "size": int(r["size"] or 0),
                # float16-строки декодируются в новый float32-массив, старые
                # float32 — view поверх bytes; лишнего удвоения памяти нет.
                # все потребители (ANN-матрица, косинус) только читают.
                "embedding": unpack_embedding(r["embedding"], dim, copy=False),
            }
            for r in rows
        ]

    def delete_space_embeddings(self, space: str) -> None:
        conn = self._conn()
        try:
            conn.execute("DELETE FROM sim.photo_embeddings WHERE space=?", (space,))
            conn.commit()
        finally:
            conn.close()

    def delete_embeddings(self, paths: Iterable[str]) -> None:
        items = [_norm(p) for p in paths]
        if not items:
            return
        conn = self._conn()
        try:
            for start in range(0, len(items), 900):
                chunk = items[start:start + 900]
                marks = ",".join("?" * len(chunk))
                conn.execute(
                    f"DELETE FROM sim.photo_embeddings WHERE path IN ({marks})", chunk
                )
            conn.commit()
        finally:
            conn.close()

    def embedding_stats(self, space: str, model_version: str | None = None) -> dict:
        conn = self._conn()
        try:
            sql = "SELECT COUNT(*) AS n, MIN(dim) AS dmin, MAX(dim) AS dmax FROM sim.photo_embeddings WHERE space=?"
            params: list[object] = [space]
            if model_version:
                sql += " AND model_version=?"
                params.append(model_version)
            row = conn.execute(sql, params).fetchone()
            versions = conn.execute(
                "SELECT model_version, COUNT(*) AS n FROM sim.photo_embeddings "
                "WHERE space=? GROUP BY model_version", (space,)
            ).fetchall()
        finally:
            conn.close()
        return {
            "count": int(row["n"]), "dim_min": row["dmin"], "dim_max": row["dmax"],
            "versions": {r["model_version"]: int(r["n"]) for r in versions},
        }
