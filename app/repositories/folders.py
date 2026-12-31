"""Репозиторий папок (mixin для Catalog)."""

import os

from app.paths import _is_under, _like_prefix, _norm
from app.repositories.base import CatalogBase


class FolderRepositoryMixin(CatalogBase):
    def replace_root_scan(self, root: str, folders: dict[str, int]):
        conn = self._conn()
        rows = []
        for path, count in folders.items():
            p = _norm(path)
            parent = os.path.dirname(p) if os.path.dirname(p) != p else None
            name = os.path.basename(p) or p
            rows.append((p, parent, name, count))
        conn.executemany(
            "INSERT INTO folders(path,parent,name,photo_count) VALUES(?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET photo_count=excluded.photo_count",
            rows,
        )
        # ensure the root's parent exists so the root can nest under it in tree mode
        root_n = _norm(root)
        root_parent = os.path.dirname(root_n)
        if root_parent and root_parent != root_n:
            conn.execute(
                "INSERT OR IGNORE INTO folders(path,parent,name,photo_count) VALUES(?,?,?,0)",
                (
                    root_parent,
                    os.path.dirname(root_parent)
                    if os.path.dirname(root_parent) != root_parent
                    else None,
                    os.path.basename(root_parent) or root_parent,
                ),
            )
        conn.commit()
        conn.close()

    def get_folders(self) -> list[dict]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT path,parent,name,photo_count FROM folders ORDER BY name COLLATE NOCASE"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def subfolder_counts(self, folder: str) -> list[dict]:
        """Direct child folders that have photos, with per-subtree totals.

        Used to build Picasa-style section headers: each returned dict has
        path, name and count (photos in that subtree, counted from the
        photos table so it is cheap and correct).

        Прежний вариант ``WHERE folder=? OR folder LIKE ?`` на таблице
        photos делал полный скан 900к+ строк на каждую папку. Теперь папки
        поддерева берём из малой таблицы folders (индекс PRIMARY KEY на path
        работает для префиксного LIKE), а фото — через folder IN (...),
        который использует индекс idx_photos_folder.
        """
        folder_n = _norm(folder)
        conn = self._conn()
        try:
            # Прямые дочерние папки — индекс idx_folders_parent
            rows = conn.execute(
                "SELECT path,name FROM folders WHERE parent=? ORDER BY name COLLATE NOCASE",
                (folder_n,),
            ).fetchall()
            children = [(r["path"], r["name"]) for r in rows]
            if not children:
                return []

            # Все папки поддерева (включая саму папку): LIKE на малой таблице
            # folders — индекс PRIMARY KEY используется для префикса.
            like = _like_prefix(folder_n)
            subtree_paths = [
                r[0]
                for r in conn.execute(
                    "SELECT path FROM folders WHERE path=? OR path LIKE ? ESCAPE '!'",
                    (folder_n, like),
                )
            ]
            if not subtree_paths:
                return []

            # Фото по всем папкам поддерева за один запрос с IN — индекс idx_photos_folder
            ph = ",".join("?" for _ in subtree_paths)
            counts = {
                row["folder"]: int(row["n"])
                for row in conn.execute(
                    f"SELECT folder, COUNT(*) AS n FROM photos "
                    f"WHERE folder IN ({ph}) GROUP BY folder",
                    subtree_paths,
                )
            }
        finally:
            conn.close()
        # суммы поддеревьев за один проход: фото папки добавляем ей самой и всем
        # её предкам до folder_n
        totals: dict[str, int] = {}
        for f, c in counts.items():
            cur = f
            while True:
                totals[cur] = totals.get(cur, 0) + c
                if cur == folder_n:
                    break
                parent = os.path.dirname(cur)
                if parent == cur or not _is_under(cur, folder_n):
                    break
                cur = parent
        result: list[dict] = []
        for path, name in children:
            n = totals.get(_norm(path), 0)
            if n:
                result.append({"path": path, "name": name, "count": n})
        return result

    def folder_sections(self, folder: str, sort: str = "name", reverse: bool = False, min_rating: int = 0) -> dict[int, dict]:
        """Заголовки секций поддерева: позиция первого фото прямого подкаталога.

        Один оконный запрос за позициями + малая таблица folders за списком
        детей. Вызывать только из фонового потока: на больших папках это
        десятки-сотни миллисекунд.
        """
        children = self.subfolder_counts(folder)
        if not children:
            return {}
        positions = self.subtree_first_positions(folder, sort, reverse, min_rating)  # type: ignore[attr-defined]
        sections: dict[int, dict] = {}
        for child in children:
            pos = positions.get(child["path"])
            if pos is not None:
                sections[pos] = {
                    "name": child["name"],
                    "path": child["path"],
                    "count": child["count"],
                }
        return sections

    def actual_folder_counts(self) -> dict[str, int]:
        '''Прямые счётчики фото по папкам (из таблицы photos, а не folders).'''
        counts, _ = self.actual_folder_stats()
        return counts

    def folder_photo_sizes(self) -> dict[str, int]:
        '''Суммарный размер фото по папкам (прямые, без поддерева).'''
        _, sizes = self.actual_folder_stats()
        return sizes

    def actual_folder_stats(self) -> tuple[dict[str, int], dict[str, int]]:
        '''Счётчики и суммарные размеры фото по папкам за один проход.'''
        conn = self._conn()
        rows = conn.execute(
            "SELECT folder, COUNT(*), COALESCE(SUM(size), 0) FROM photos GROUP BY folder"
        ).fetchall()
        conn.close()
        counts: dict[str, int] = {}
        sizes: dict[str, int] = {}
        for r in rows:
            counts[r[0]] = int(r[1] or 0)
            sizes[r[0]] = int(r[2] or 0)
        return counts, sizes

    def folder_counts_by_path(self, paths: list[str]) -> dict[str, int]:
        """photo_count per folder path (for search section headers)."""
        if not paths:
            return {}
        conn = self._conn()
        out: dict[str, int] = {}
        # Chunk to stay under SQLite parameter limits.
        for i in range(0, len(paths), 500):
            chunk = paths[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT path,photo_count FROM folders WHERE path IN ({marks})", chunk
            ):
                out[r["path"]] = r["photo_count"] or 0
        conn.close()
        return out

    def root_photo_total(self, root: str) -> int:
        """Сумма photo_count по папкам корня и всем его подпапкам."""
        root_n = _norm(root)
        conn = self._conn()
        try:
            # Все папки поддерева корня: LIKE на малой таблице folders
            like = _like_prefix(root_n)
            subtree_paths = [
                r[0]
                for r in conn.execute(
                    "SELECT path FROM folders WHERE path=? OR path LIKE ? ESCAPE '!'",
                    (root_n, like),
                )
            ]
            if not subtree_paths:
                return 0
            ph = ",".join("?" for _ in subtree_paths)
            row = conn.execute(
                f"SELECT COALESCE(SUM(photo_count), 0) FROM folders "
                f"WHERE path IN ({ph})",
                subtree_paths,
            ).fetchone()
            return int(row[0])
        finally:
            conn.close()

    def prune_outside_roots(self) -> int:
        """Удалить записи папок вне корней (осиротевшие, например Downloads).

        Остаются корни со всеми подпапками и предки корней (предки нужны
        для иерархии в древе). Возвращает число удалённых строк.
        """
        roots = [r["path"] for r in self.list_roots()]
        if not roots:
            return 0
        roots_n = [_norm(r) for r in roots]
        ancestors: set[str] = set()
        for r in roots_n:
            cur = r
            while cur:
                ancestors.add(os.path.normcase(cur))
                parent = os.path.dirname(cur)
                if parent == cur or not parent:
                    break
                cur = parent

        def keep(path: str) -> bool:
            p = _norm(path)
            if os.path.normcase(p) in ancestors:
                return True
            return any(_is_under(p, r) for r in roots_n)

        conn = self._conn()
        rows = conn.execute("SELECT path FROM folders").fetchall()
        doomed = [r["path"] for r in rows if not keep(r["path"])]
        # Папки вне корней могут содержать фото (например, старые записи
        # Downloads). Их нужно удалить вместе с хеш-кэшем, иначе фото
        # остаются в обзоре/поиске, а sim.file_hashes — осиротевшими.
        feature_entries: list[tuple] = []
        for i in range(0, len(doomed), 500):
            chunk = doomed[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            photo_rows = conn.execute(
                f"SELECT path, size, mtime FROM photos WHERE folder IN ({marks})", chunk
            ).fetchall()
            photo_paths = [r["path"] for r in photo_rows]
            feature_entries.extend(
                (r["path"], r["size"], r["mtime"]) for r in photo_rows
            )
            if photo_paths:
                self._delete_photo_dependents(conn, photo_paths)
            conn.execute(f"DELETE FROM photos WHERE folder IN ({marks})", chunk)
        conn.executemany("DELETE FROM folders WHERE path=?", [(p,) for p in doomed])
        conn.executemany("DELETE FROM folder_scan WHERE path=?", [(p,) for p in doomed])
        conn.commit()
        conn.close()
        if feature_entries:
            self._forget_feature_cache(feature_entries)
        return len(doomed)

