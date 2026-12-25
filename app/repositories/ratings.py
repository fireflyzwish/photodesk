"""Оценки фотографий: 1..10 звёзд, хранятся в catalog.db."""

from __future__ import annotations

import time

from app.paths import _norm


class RatingRepositoryMixin:
    def set_rating(self, path: str, stars: int):
        """Поставить оценку 1..10; 0 удаляет оценку."""
        stars = int(stars)
        if stars not in range(0, 11):
            raise ValueError("rating must be 0..10")
        key = _norm(path)
        conn = self._conn()
        try:
            if stars == 0:
                conn.execute("DELETE FROM photo_ratings WHERE path=?", (key,))
            else:
                conn.execute(
                    "INSERT INTO photo_ratings(path, stars, updated) VALUES(?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET stars=excluded.stars, updated=excluded.updated",
                    (key, stars, int(time.time())),
                )
            conn.commit()
        finally:
            conn.close()

    def set_ratings(self, paths: list[str], stars: int):
        """Массово выставить одну оценку списку фото (0 снимает оценку)."""
        stars = int(stars)
        if stars not in range(0, 11):
            raise ValueError("rating must be 0..10")
        if not paths:
            return
        keys = [_norm(p) for p in paths if p]
        if not keys:
            return
        conn = self._conn()
        try:
            if stars == 0:
                conn.executemany(
                    "DELETE FROM photo_ratings WHERE path=?",
                    [(p,) for p in keys],
                )
            else:
                now = int(time.time())
                conn.executemany(
                    "INSERT INTO photo_ratings(path, stars, updated) VALUES(?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET stars=excluded.stars, updated=excluded.updated",
                    [(p, stars, now) for p in keys],
                )
            conn.commit()
        finally:
            conn.close()

    def rating_for_photo(self, path: str) -> int:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT stars FROM photo_ratings WHERE path=?", (_norm(path),)
            ).fetchone()
            return int(row["stars"]) if row is not None else 0
        finally:
            conn.close()

    def ratings_for_paths(self, paths: list[str]) -> dict[str, int]:
        if not paths:
            return {}
        keys = [_norm(p) for p in paths]
        out: dict[str, int] = {}
        conn = self._conn()
        try:
            for start in range(0, len(keys), 500):
                part = keys[start:start + 500]
                marks = ",".join("?" for _ in part)
                for row in conn.execute(
                    f"SELECT path, stars FROM photo_ratings WHERE path IN ({marks})", part
                ):
                    out[row["path"]] = int(row["stars"])
        finally:
            conn.close()
        return out

    def photos_with_ratings(
        self, folder: str | None = None, min_rating: int = 0, subtree: bool = False,
        sort: str | None = None, reverse: bool = False,
    ) -> list[dict]:
        """Оценённые фото. min_rating — порог «не ниже».

        Без ``sort`` сохраняет историческое поведение (сначала с высокой оценкой)
        для совместимости API; UI передаёт выбранную пользователем сортировку.

        По умолчанию folder — точное совпадение (как раньше). subtree=True
        включает фото из всех вложенных папок: корень без собственных фото
        иначе показывал пустую сетку при ненулевом счётчике в дереве.
        """
        conn = self._conn()
        try:
            params: list = []
            if folder is None:
                where = ""
            elif subtree:
                subs = self._subtree_folder_paths(conn, folder)
                placeholders = ",".join("?" for _ in subs)
                where = f"WHERE photos.folder IN ({placeholders})"
                params.extend(subs)
            else:
                where = "WHERE photos.folder=?"
                params.extend([_norm(folder)])
            rating = int(min_rating or 0)
            if rating > 0:
                where += (" AND " if where else "WHERE ") + "photo_ratings.stars >= ?"
                params.append(rating)
            if sort is None:
                order = "photo_ratings.stars DESC, photos.name COLLATE NOCASE ASC"
            elif sort == "date":
                order = (
                    f"photos.mtime {'DESC' if reverse else 'ASC'}, "
                    f"photos.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, photos.path"
                )
            elif sort == "size":
                order = (
                    f"photos.size {'DESC' if reverse else 'ASC'}, "
                    f"photos.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, photos.path"
                )
            else:
                order = (
                    f"photos.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, photos.path"
                )
            rows = conn.execute(
                "SELECT photos.*, photo_ratings.stars AS rating FROM photos "
                "JOIN photo_ratings ON photo_ratings.path=photos.path "
                f"{where} ORDER BY {order}",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def rated_folder_counts(self) -> dict[str, int]:
        """Папки, в которых есть оценки, с числом оценённых фото."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT folder, COUNT(*) AS n FROM photos "
                "JOIN photo_ratings ON photo_ratings.path = photos.path "
                "GROUP BY folder"
            ).fetchall()
            return {r["folder"]: int(r["n"]) for r in rows}
        finally:
            conn.close()

    def delete_ratings(self, paths: list[str]) -> int:
        if not paths:
            return 0
        keys = [_norm(p) for p in paths]
        conn = self._conn()
        try:
            cur = conn.executemany(
                "DELETE FROM photo_ratings WHERE path=?", [(p,) for p in keys]
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()
