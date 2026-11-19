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
        conn.execute(f"DELETE FROM photos WHERE {cond}", params)
        conn.execute(f"DELETE FROM sim.file_hashes WHERE {cond}", params)
        conn.execute(f"DELETE FROM folders WHERE {cond}", params)
        conn.execute(f"DELETE FROM folder_scan WHERE {cond}", params)
        conn.commit()
        conn.close()

