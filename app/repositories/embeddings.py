"""Версионированные векторные признаки внешних моделей (DINOv2 и др.).

Отдельная таблица в similarity.db: одна строка на (путь, пространство,
модель, версия). BLOB — float32, dim хранится явно (в старом photo_semantic
размерность была захардкожена 424 при реальном векторе 232).
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

from app.paths import _norm
from app.repositories.base import CatalogBase


class EmbeddingRepositoryMixin(CatalogBase):
    def upsert_embeddings(self, rows: Iterable[tuple]) -> None:
        """row = (path, space, model_id, model_version, dim, mtime, blob)
        или (path, space, model_id, model_version, dim, mtime, size, blob).

        size добавлен (finding 3) для инвалидации кэша по (mtime, size);
        7-элементный формат поддержан для обратной совместимости (size=0).
        """
        items = []
        for r in rows:
            if len(r) == 8:
                items.append((_norm(r[0]), str(r[1]), str(r[2]), str(r[3]),
                              int(r[4]), int(r[5] or 0), int(r[6] or 0), r[7]))
            else:
                items.append((_norm(r[0]), str(r[1]), str(r[2]), str(r[3]),
                              int(r[4]), int(r[5] or 0), 0, r[6]))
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
            vector = np.frombuffer(r["embedding"], dtype=np.float32).copy()
            out.append({
                "path": r["path"],
                "embedding": vector,
                "dim": int(r["dim"]),
                "mtime": int(r["mtime"]),
            })
        return out

    def get_space_embedding(self, path: str, space: str, model_version: str | None = None):
        conn = self._conn()
        try:
            sql = ("SELECT embedding FROM sim.photo_embeddings WHERE path=? AND space=?")
            params: list[object] = [_norm(path), space]
            if model_version:
                sql += " AND model_version=?"
                params.append(model_version)
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return np.frombuffer(row["embedding"], dtype=np.float32).copy()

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
                # без .copy(): frombuffer-view ссылается на bytes строки,
                # которые и так держатся в rows; лишнего удвоения памяти нет.
                # все потребители (ANN-матрица, косинус) только читают.
                "embedding": np.frombuffer(r["embedding"], dtype=np.float32),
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
