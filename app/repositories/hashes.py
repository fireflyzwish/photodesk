"""Репозиторий хешей (mixin для Catalog)."""

from app.paths import _like_prefix, _norm
from app.repositories.base import CatalogBase


class HashRepositoryMixin(CatalogBase):
    # Что ещё нужно захешировать...
    # коррелированный EXISTS по индексу idx_photos_size: O(log N) на строку.
    # Прежний `size IN (SELECT ... GROUP BY size)` пересчитывал группировку
    # всей таблицы на каждой пачке хеширования (O(N²/пачка) за проход).
    _HASH_TWIN = (
        "EXISTS(SELECT 1 FROM photos q WHERE q.size = p.size AND q.path != p.path)"
    )
    _HASH_STALE = "(h.path IS NULL OR h.size != p.size OR h.mtime != p.mtime)"

    def hash_cache_all(self) -> dict[str, dict]:
        """Весь кеш хешей: path → {size, mtime, sha256, dhash}."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT path, size, mtime, sha256, dhash FROM sim.file_hashes"
        ).fetchall()
        conn.close()
        return {r["path"]: dict(r) for r in rows}

    def duplicate_sha256_map(self) -> dict[str, str]:
        """Пути точных копий → их SHA-256.

        У копий идентичны байты, поэтому pHash можно посчитать один раз на
        всю группу, а семантический эмбеддинг не нужен вовсе (копии находит
        pHash/dHash).
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path, sha256 FROM sim.file_hashes WHERE sha256 IS NOT NULL AND sha256 IN "
                "(SELECT sha256 FROM sim.file_hashes WHERE sha256 IS NOT NULL "
                "GROUP BY sha256 HAVING COUNT(*) > 1)"
            ).fetchall()
        finally:
            conn.close()
        return {r["path"]: r["sha256"] for r in rows}

    def paths_missing_dhash(self) -> set[str]:
        """Пути файлов, у которых ещё нет dHash в кэше.

        Один JOIN вместо одиночного SELECT на каждый файл: на библиотеке
        в 900k фото это экономило ~900k запросов при каждом поиске дубликатов.
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT p.path FROM photos p LEFT JOIN sim.file_hashes h ON h.path=p.path "
                "WHERE h.dhash IS NULL"
            ).fetchall()
        finally:
            conn.close()
        return {r["path"] for r in rows}

    def hash_cache_put_many(
        self, items: list[tuple]
    ):
        """Кешировать хеши пачкой: [(path, size, mtime, sha256, dhash, block_sha256?)].

        Если size/mtime файла не менялись — старые значения полей
        сохраняются (разные проходы дополняют кеш), иначе сбрасываются.
        """
        if not items:
            return
        norm_items = []
        for it in items:
            path, size, mtime = it[0], it[1], it[2]
            sha256 = it[3] if len(it) > 3 else None
            dhash = it[4] if len(it) > 4 else None
            block = it[5] if len(it) > 5 else None
            norm_items.append((_norm(path), size, mtime, sha256, dhash, block))
        conn = self._conn()
        try:
            conn.executemany(
                "INSERT INTO sim.file_hashes(path,size,mtime,sha256,dhash,block_sha256) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                "size=excluded.size, mtime=excluded.mtime, "
                "sha256=CASE WHEN excluded.size != sim.file_hashes.size "
                "OR excluded.mtime != sim.file_hashes.mtime "
                "THEN excluded.sha256 "
                "ELSE COALESCE(excluded.sha256, sim.file_hashes.sha256) END, "
                "dhash=CASE WHEN excluded.size != sim.file_hashes.size "
                "OR excluded.mtime != sim.file_hashes.mtime "
                "THEN excluded.dhash "
                "ELSE COALESCE(excluded.dhash, sim.file_hashes.dhash) END, "
                # блочный хеш обязан инвалидироваться при смене файла так же,
                # как sha256/dhash: иначе после правки файла остаётся старый
                # block_sha256 и блочное сравнение даёт ложные совпадения
                "block_sha256=CASE WHEN excluded.size != sim.file_hashes.size "
                "OR excluded.mtime != sim.file_hashes.mtime "
                "THEN excluded.block_sha256 "
                "ELSE COALESCE(excluded.block_sha256, sim.file_hashes.block_sha256) END",
                norm_items,
            )
            conn.commit()
        finally:
            conn.close()

    def _hash_pending_where(self) -> str:
        return (
            f"({self._HASH_STALE} OR h.dhash IS NULL "
            f"OR (h.sha256 IS NULL AND {self._HASH_TWIN}))"
        )

    def hash_pending_count(self) -> int:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM photos p LEFT JOIN sim.file_hashes h ON h.path = p.path "
                f"WHERE {self._hash_pending_where()}"
            ).fetchone()[0]
        finally:
            conn.close()

    def hash_queue(self, after_rowid: int, limit: int) -> list[dict]:
        """Следующая пачка файлов для фонового хеширования (по rowid, без повторов)."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT p.rowid AS rid, p.path, p.size, p.mtime, "
                f"{self._HASH_STALE} AS stale, h.dhash AS dhash, h.sha256 AS sha, "
                f"{self._HASH_TWIN} AS twin "
                "FROM photos p LEFT JOIN sim.file_hashes h ON h.path = p.path "
                f"WHERE p.rowid > ? AND {self._hash_pending_where()} "
                "ORDER BY p.rowid LIMIT ?",
                (after_rowid, limit),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            stale = bool(r["stale"])
            out.append(
                {
                    "rid": r["rid"],
                    "path": r["path"],
                    "size": r["size"],
                    "mtime": r["mtime"],
                    "need_dhash": stale or r["dhash"] is None,
                    "need_sha": bool(r["twin"]) and (stale or r["sha"] is None),
                }
            )
        return out

    def hash_queue_for_paths(self, paths: list[str], limit: int) -> list[dict]:
        """Пачка хеширования для указанных путей (приоритетные)."""
        if not paths:
            return []
        conn = self._conn()
        try:
            marks = ",".join("?" * len(paths))
            rows = conn.execute(
                "SELECT p.rowid AS rid, p.path, p.size, p.mtime, "
                f"{self._HASH_STALE} AS stale, h.dhash AS dhash, h.sha256 AS sha, "
                f"{self._HASH_TWIN} AS twin "
                "FROM photos p LEFT JOIN sim.file_hashes h ON h.path = p.path "
                f"WHERE p.path IN ({marks}) AND {self._hash_pending_where()} "
                "LIMIT ?",
                list(paths) + [limit],
            ).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            stale = bool(r["stale"])
            out.append(
                {
                    "rid": r["rid"],
                    "path": r["path"],
                    "size": r["size"],
                    "mtime": r["mtime"],
                    "need_dhash": stale or r["dhash"] is None,
                    "need_sha": bool(r["twin"]) and (stale or r["sha"] is None),
                }
            )
        return out

    def hash_cache_put(
        self,
        path: str,
        size: int,
        mtime: int,
        sha256: str | None = None,
        dhash: str | None = None,
    ):
        self.hash_cache_put_many([(path, size, mtime, sha256, dhash)])

    def hash_cache_get(self, path: str) -> dict | None:
        conn = self._conn()
        row = conn.execute(
            "SELECT path, size, mtime, sha256, dhash FROM sim.file_hashes WHERE path=?",
            (_norm(path),),
        ).fetchone()
        conn.close()
        return dict(row) if row else None

    def clear_hash_cache(self) -> None:
        """Полностью очистить кэш хешей (для «Перехешировать всё»)."""
        conn = self._conn()
        try:
            conn.execute("DELETE FROM sim.file_hashes")
            conn.commit()
        finally:
            conn.close()

    def drop_hash_cache(self, paths: list[str]):
        if not paths:
            return
        conn = self._conn()
        conn.executemany(
            "DELETE FROM sim.file_hashes WHERE path=?", [(_norm(p),) for p in paths]
        )
        conn.commit()
        conn.close()

    def photos_for_search(self, scope: str | None) -> list[dict]:
        """path/size/mtime/thumb для поиска дубликатов: вся база или scope.

        Путь к закэшированной миниатюре включён, чтобы сетка результатов
        переиспользовала кэш, а не генерировала эскизы заново.
        """
        conn = self._conn()
        if scope:
            rows = conn.execute(
                "SELECT path, folder, size, mtime, thumb FROM photos "
                "WHERE folder=? OR folder LIKE ? ESCAPE '!' ORDER BY path",
                (_norm(scope), _like_prefix(scope)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT path, folder, size, mtime, thumb FROM photos ORDER BY path"
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def search_rows(self, scope: str | None, chunk: int = 50000):
        """Для поиска дубликатов: (path, size, mtime, dhash) по области, по пути.

        dHash берётся из кэша, только если size/mtime файла совпали с кэшем;
        иначе None (нужно хешировать). Строки отдаются порциями — вся база не
        превращается в список словарей.
        """
        conn = self._conn()
        try:
            base = (
                "SELECT p.path, p.size, p.mtime, "
                "CASE WHEN h.size = p.size AND h.mtime = p.mtime THEN h.dhash END "
                "FROM photos p LEFT JOIN sim.file_hashes h ON h.path = p.path "
            )
            from app.imaging import IMAGE_EXTS
            _img_clause, _img_params = self._ext_clause(IMAGE_EXTS, "p.path")
            if scope:
                cur = conn.execute(
                    base + "WHERE (p.folder=? OR p.folder LIKE ? ESCAPE '!') AND " + _img_clause + " ORDER BY p.path",
                    (_norm(scope), _like_prefix(scope)) + _img_params,
                )
            else:
                cur = conn.execute(base + "WHERE " + _img_clause + " ORDER BY p.path", _img_params)
            while True:
                rows = cur.fetchmany(chunk)
                if not rows:
                    break
                for r in rows:
                    yield (r[0], r[1], r[2], r[3])
        finally:
            conn.close()

    def count_in_scope(self, scope: str | None) -> int:
        conn = self._conn()
        try:
            from app.imaging import IMAGE_EXTS
            _img_clause, _img_params = self._ext_clause(IMAGE_EXTS, "path")
            if scope:
                return conn.execute(
                    "SELECT COUNT(*) FROM photos WHERE (folder=? OR folder LIKE ? ESCAPE '!') AND " + _img_clause,
                    (_norm(scope), _like_prefix(scope)) + _img_params,
                ).fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM photos WHERE " + _img_clause, _img_params).fetchone()[0]
        finally:
            conn.close()

    def scope_signature(self, scope: str | None) -> tuple[int, int, int, int]:
        """Быстрая подпись области поиска: (число фото, сумма размеров, min mtime, max mtime).

        Используется для проверки актуальности кэша результатов поиска дубликатов
        без полного обхода таблицы.
        """
        conn = self._conn()
        try:
            if scope:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size), 0), "
                    "COALESCE(MIN(mtime), 0), COALESCE(MAX(mtime), 0) "
                    "FROM photos WHERE folder=? OR folder LIKE ? ESCAPE '!'",
                    (_norm(scope), _like_prefix(scope)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size), 0), "
                    "COALESCE(MIN(mtime), 0), COALESCE(MAX(mtime), 0) FROM photos"
                ).fetchone()
            return (int(row[0]), int(row[1]), int(row[2]), int(row[3]))
        finally:
            conn.close()

    def sha_cache(self, paths: list[str], chunk: int = 500) -> dict[str, tuple]:
        """path → (size, mtime, sha256) из кэша хешей для заданных файлов."""
        out: dict[str, tuple] = {}
        conn = self._conn()
        try:
            for s in range(0, len(paths), chunk):
                part = paths[s:s + chunk]
                marks = ",".join("?" * len(part))
                for r in conn.execute(
                    "SELECT path, size, mtime, sha256 FROM sim.file_hashes "
                    f"WHERE sha256 IS NOT NULL AND path IN ({marks})",
                    part,
                ):
                    out[r["path"]] = (r["size"], r["mtime"], r["sha256"])
        finally:
            conn.close()
        return out

