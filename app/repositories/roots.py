"""Репозиторий корней (mixin для Catalog)."""

import os

from app.paths import _norm
from app.repositories.base import CatalogBase


class RootRepositoryMixin(CatalogBase):
    def add_root(self, path: str, mode: str = "always"):
        conn = self._conn()
        conn.execute(
            "INSERT OR IGNORE INTO roots(path,mode) VALUES(?,?)", (_norm(path), mode)
        )
        conn.commit()
        conn.close()

    def list_roots(self) -> list[dict]:
        conn = self._conn()
        rows = conn.execute("SELECT path,mode FROM roots ORDER BY path COLLATE NOCASE").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def set_root_mode(self, path: str, mode: str):
        conn = self._conn()
        conn.execute("UPDATE roots SET mode=? WHERE path=?", (mode, _norm(path)))
        conn.commit()
        conn.close()

    def remove_root(self, path: str):
        conn = self._conn()
        conn.execute("DELETE FROM roots WHERE path=?", (_norm(path),))
        conn.commit()
        conn.close()

    def rename_folder(self, old: str, new: str) -> int:
        """Переименовать папку в каталоге: сдвинуть все вложенные пути.

        Работает и для корня, и для обычной папки. Возвращает число
        затронутых строк photos; файлы на диске не трогает.
        """
        old_n = _norm(old)
        new_n = _norm(new)
        if old_n == new_n or not old_n or not new_n:
            return 0

        def cond(col: str):
            if os.name == "nt":
                return (
                    f"(lower({col}) = lower(?) OR "
                    f"(substr(lower({col}), 1, ?) = lower(?) "
                    f"AND substr(lower({col}), ? + 1, 1) IN ('\\', '/')))"
                )
            return (
                f"({col} = ? OR "
                f"(substr({col}, 1, ?) = ? "
                f"AND substr({col}, ? + 1, 1) IN ('/', '\\')))"
            )

        def params():
            if os.name == "nt":
                return (old_n, len(old_n), old_n, len(old_n))
            return (old_n, len(old_n), old_n, len(old_n))

        def shift(col: str):
            # path is a SQL string literal: quote single quotes
            literal = new_n.replace("'", "''")
            return f"'{literal}' || substr({col}, ?)", (len(old_n) + 1,)

        conn = self._conn()
        try:
            # don't overwrite an existing folder
            clash = conn.execute(
                "SELECT 1 FROM folders WHERE path=? LIMIT 1", (new_n,)
            ).fetchone()
            if clash:
                raise ValueError("папка с таким именем уже есть в каталоге")

            moved_rows = conn.execute(
                f"SELECT path, size, mtime FROM photos WHERE {cond('path')}", params()
            ).fetchall()
            shifted_count = len(moved_rows)

            replacements = [
                ("photos", "path"),
                ("photos", "folder"),
                ("folders", "path"),
                ("folders", "parent"),
                ("folder_scan", "path"),
                ("photo_tags", "path"),
                ("photo_ratings", "path"),
                ("ml_errors", "path"),
                ("roots", "path"),
                ("sim.file_hashes", "path"),
                ("sim.photo_semantic", "path"),
                ("sim.photo_embeddings", "path"),
                ("corrupted_files", "path"),
            ]
            for table, col in replacements:
                expr, extra = shift(col)
                # sim.* — attached schema, its name must be quoted
                qualified = ".".join(f'"{part}"' for part in table.split("."))
                conn.execute(
                    f"UPDATE {qualified} SET {col}={expr} WHERE {cond(col)}",
                    extra + params(),
                )
            conn.commit()
        finally:
            conn.close()
        if moved_rows:
            self._forget_feature_cache(
                [(r["path"], r["size"], r["mtime"]) for r in moved_rows]
            )
        return int(shifted_count)

    def delete_root_content(self, path: str):
        """Remove catalog rows for a root (files on disk are untouched).

        Удаление идёт по префиксу пути в обеих таблицах — не полагаемся на
        наличие строк в folders (их может не быть, если корень сканировался
        только в workers.scanRoot без replace_root_scan).
        """
        root = _norm(path)
        conn = self._conn()
        # path = root  ИЛИ  path начинается с root + разделитель
        if os.name == "nt":
            cond = (
                "(lower(path) = lower(?) OR "
                "(substr(lower(path), 1, ?) = lower(?) "
                "AND substr(lower(path), ? + 1, 1) IN ('\\', '/')))"
            )
            params = (root, len(root), root, len(root))
        else:
            cond = (
                "(path = ? OR "
                "(substr(path, 1, ?) = ? "
                "AND substr(path, ? + 1, 1) IN ('/', '\\')))"
            )
            params = (root, len(root), root, len(root))
        removed_rows = conn.execute(
            f"SELECT path, size, mtime FROM photos WHERE {cond}", params
        ).fetchall()
        # Зависимые от пути таблицы не имеют FK на photos — чистим явно,
        # иначе после «Убрать из базы» остаются оценки, semantic/ML-векторы
        # и ошибки индексации, которые «воскресают» при повторном добавлении.
        for table in (
            "photo_ratings",
            "ml_errors",
            "corrupted_files",
            "sim.file_hashes",
            "sim.photo_semantic",
            "sim.photo_embeddings",
        ):
            conn.execute(f"DELETE FROM {table} WHERE {cond}", params)
        conn.execute(f"DELETE FROM photos WHERE {cond}", params)
        conn.execute(f"DELETE FROM folders WHERE {cond}", params)
        conn.execute(f"DELETE FROM folder_scan WHERE {cond}", params)
        conn.commit()
        conn.close()
        if removed_rows:
            self._forget_feature_cache(
                [(r["path"], r["size"], r["mtime"]) for r in removed_rows]
            )

