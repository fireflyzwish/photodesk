"""Репозиторий семантического индекса дубликатов (mixin для Catalog).

Хранит pHash, векторный эмбеддинг и время съёмки для каждого фото —
используется многоуровневым поиском дубликатов (DuplicateSearchController).
"""

from __future__ import annotations

from collections.abc import Iterable

from app.paths import _like_prefix, _norm
from app.repositories.base import CatalogBase
from app.semantic import EMBEDDING_VERSION, blob_to_embedding


class SemanticRepositoryMixin(CatalogBase):
    def upsert_semantic(
        self,
        rows: Iterable[tuple[str, str | None, bytes | None, float | None, int | None]],
    ) -> None:
        """Запись/обновление семантических данных пачкой.

        row = (path, phash_hex, embedding_blob, exif_dt_unix, mtime_unix)
        Каждая запись помечается текущей версией алгоритма эмбеддинга:
        строки с более старой версией пересчитываются при следующем поиске.
        """
        rows = [
            (_norm(p), ph, emb, exif, mt, EMBEDDING_VERSION)
            for p, ph, emb, exif, mt in rows
        ]
        if not rows:
            return
        conn = self._conn()
        try:
            conn.executemany(
                "INSERT INTO sim.photo_semantic(path,phash,embedding,exif_dt,mtime,emb_ver) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "phash=excluded.phash, embedding=excluded.embedding, "
                "exif_dt=excluded.exif_dt, mtime=excluded.mtime, "
                "emb_ver=excluded.emb_ver",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def delete_semantic(self, paths: Iterable[str]) -> None:
        paths = [_norm(p) for p in paths]
        if not paths:
            return
        conn = self._conn()
        try:
            marks = ",".join("?" * len(paths))
            conn.execute(
                f"DELETE FROM sim.photo_semantic WHERE path IN ({marks})", paths
            )
            conn.commit()
        finally:
            conn.close()

    def get_semantic(self, path: str) -> dict | None:
        """Возвращает {path, phash, embedding, exif_dt, mtime, emb_ver} или None."""
        path_n = _norm(path)
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT path, phash, embedding, exif_dt, mtime, emb_ver "
                "FROM sim.photo_semantic WHERE path=?",
                (path_n,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        emb = blob_to_embedding(row["embedding"]) if row["embedding"] else None
        return {
            "path": row["path"],
            "phash": row["phash"],
            "embedding": emb,
            "exif_dt": row["exif_dt"],
            "mtime": row["mtime"],
            "emb_ver": int(row["emb_ver"] or 0),
        }

    def get_all_semantic(self) -> list[dict]:
        """Все семантические записи (для полной переиндексации).

        Внимание: загружает embedding в память. Для больших баз предпочитайте
        ``get_all_semantic_paths()``, которая возвращает только пути и pHash.
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, phash, embedding, exif_dt, mtime FROM sim.photo_semantic"
            ).fetchall()
        finally:
            conn.close()
        out = []
        for row in rows:
            emb = blob_to_embedding(row["embedding"]) if row["embedding"] else None
            out.append({
                "path": row["path"],
                "phash": row["phash"],
                "embedding": emb,
                "exif_dt": row["exif_dt"],
                "mtime": row["mtime"],
            })
        return out

    def get_embedding(self, path: str):
        """Загрузить один эмбеддинг по пути (для ленивого доступа больших баз)."""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT embedding FROM sim.photo_semantic WHERE path=?", (_norm(path),)
            ).fetchone()
        finally:
            conn.close()
        if row is None or not row["embedding"]:
            return None
        return blob_to_embedding(row["embedding"])

    def get_stale_semantic_paths(self) -> list[str]:
        """Пути записей с устаревшей версией эмбеддинга (emb_ver < EMBEDDING_VERSION)."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path FROM sim.photo_semantic WHERE emb_ver < ?",
                (EMBEDDING_VERSION,),
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows]

    def get_all_semantic_paths(self) -> list[dict]:
        """Все семантические записи без embedding (только path, phash, exif_dt, mtime).

        Используется для экономии памяти на больших базах: не загружает 232-мерные
        векторы в RAM, когда нужны только пути и отпечатки.
        Возвращает также emb_ver — версию алгоритма эмбеддинга записи.
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, phash, exif_dt, mtime, emb_ver FROM sim.photo_semantic"
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "path": r["path"],
                "phash": r["phash"],
                "embedding": None,
                "exif_dt": r["exif_dt"],
                "mtime": r["mtime"],
                "emb_ver": int(r["emb_ver"] or 0),
            }
            for r in rows
        ]

    def get_semantic_paths_in_scope(self, scope: str) -> list[dict]:
        """Семантические записи (без embedding) для файлов внутри области scope."""
        scope_n = _norm(scope)
        like = _like_prefix(scope_n)
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, phash, exif_dt, mtime, emb_ver FROM sim.photo_semantic "
                "WHERE path IN (SELECT path FROM photos WHERE folder=? OR folder LIKE ? ESCAPE '!')",
                (scope_n, like),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "path": r["path"],
                "phash": r["phash"],
                "embedding": None,
                "exif_dt": r["exif_dt"],
                "mtime": r["mtime"],
                "emb_ver": int(r["emb_ver"] or 0),
            }
            for r in rows
        ]

    def get_semantic_in_scope(self, scope: str) -> list[dict]:
        """Семантические записи С embedded-векторами только внутри области.

        ``get_all_semantic()`` + фильтрация по path загружала бы все эмбеддинги
        библиотеки (сотни МБ) даже для поиска по одной папке. Здесь выборка
        SQL-запросом на стороне БД.
        """
        scope_n = _norm(scope)
        like = _like_prefix(scope_n)
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, phash, embedding, exif_dt, mtime FROM sim.photo_semantic "
                "WHERE path IN (SELECT path FROM photos WHERE folder=? OR folder LIKE ? ESCAPE '!')",
                (scope_n, like),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "path": r["path"],
                "phash": r["phash"],
                "embedding": blob_to_embedding(r["embedding"]) if r["embedding"] else None,
                "exif_dt": r["exif_dt"],
                "mtime": r["mtime"],
            }
            for r in rows
        ]

    def get_semantic_by_phash_prefix(self, prefix: str, limit: int = 5000) -> list[dict]:
        """Записи с pHash, начинающимся с prefix — для bucketed сравнения."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, phash, embedding, exif_dt, mtime FROM sim.photo_semantic "
                "WHERE phash IS NOT NULL AND phash LIKE ? ESCAPE '!' LIMIT ?",
                (prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%", limit),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for row in rows:
            emb = blob_to_embedding(row["embedding"]) if row["embedding"] else None
            out.append({
                "path": row["path"],
                "phash": row["phash"],
                "embedding": emb,
                "exif_dt": row["exif_dt"],
                "mtime": row["mtime"],
            })
        return out

    def get_semantic_in_time_window(
        self, t_min: float, t_max: float, limit: int = 5000
    ) -> list[dict]:
        """Записи со временем съёмки в окне [t_min, t_max] — burst-кандидаты."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, phash, embedding, exif_dt, mtime FROM sim.photo_semantic "
                "WHERE (exif_dt IS NOT NULL AND exif_dt BETWEEN ? AND ?) "
                "   OR (mtime IS NOT NULL AND mtime BETWEEN ? AND ?) "
                "LIMIT ?",
                (t_min, t_max, t_min, t_max, limit),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for row in rows:
            emb = blob_to_embedding(row["embedding"]) if row["embedding"] else None
            out.append({
                "path": row["path"],
                "phash": row["phash"],
                "embedding": emb,
                "exif_dt": row["exif_dt"],
                "mtime": row["mtime"],
            })
        return out

    def clear_semantic(self, scope: str | None = None) -> None:
        """Очистить семантический индекс (для переиндексации при rebuild)."""
        conn = self._conn()
        try:
            if scope:
                conn.execute(
                    "DELETE FROM sim.photo_semantic WHERE path IN "
                    "(SELECT path FROM photos WHERE folder=? OR folder LIKE ? ESCAPE '!')",
                    (_norm(scope), _like_prefix(scope)),
                )
            else:
                conn.execute("DELETE FROM sim.photo_semantic")
            conn.commit()
        finally:
            conn.close()
