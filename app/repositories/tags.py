"""Репозиторий тегов (mixin для Catalog)."""


from app.paths import _norm
from app.repositories.base import CatalogBase


class TagRepositoryMixin(CatalogBase):
    def list_tags(self) -> list[tuple[str, int]]:
        """Все теги по алфавиту (регистр не важен) со счётчиком фото.

        Теги без единого фото тоже показываются — иначе только что
        созданный тег мгновенно исчезал бы из панели.
        """
        conn = self._conn()
        rows = conn.execute(
            "SELECT t.name AS name, COUNT(pt.path) AS n "
            "FROM tags t LEFT JOIN photo_tags pt "
            "  ON pt.tag = t.name COLLATE NOCASE "
            "GROUP BY t.name"
        ).fetchall()
        conn.close()
        tags = [(r["name"], r["n"]) for r in rows]
        # SQLite NOCASE не сворачивает кириллицу — сортируем в Python
        return sorted(tags, key=lambda t: t[0].lower())

    def colors_for_tags(self, tags: list[str]) -> dict[str, str]:
        """Найденные в БД custom-цвета тегов: name -> #RRGGBB."""
        if not tags:
            return {}
        conn = self._conn()
        out: dict[str, str] = {}
        wanted = {t.casefold() for t in tags}
        for (name, color) in conn.execute("SELECT name, color FROM tags"):
            if name.casefold() in wanted and color:
                out[name] = str(color)
        conn.close()
        return out

    def set_tag_color(self, name: str, color: str | None) -> None:
        """Задать/сбросить цвет ярлыка тега (None — вернуть авто-цвет)."""
        conn = self._conn()
        real = self._canon_tag(conn, name) or name
        conn.execute("UPDATE tags SET color=? WHERE name=? COLLATE NOCASE", (color, real))
        conn.commit()
        conn.close()

    def tags_for_paths(self, paths: list[str], chunk: int = 500) -> dict[str, list[str]]:
        """Теги для набора фото одной рекомендацией (для карточек leaching)."""
        if not paths:
            return {}
        out: dict[str, list[str]] = {}
        conn = self._conn()
        for start in range(0, len(paths), chunk):
            part = [str(p) for p in paths[start:start + chunk]]
            marks = ",".join("?" * len(part))
            for row in conn.execute(
                f"SELECT pt.path AS path, pt.tag AS tag FROM photo_tags pt "
                f"WHERE pt.path IN ({marks})", part,
            ):
                out.setdefault(row["path"], []).append(row["tag"])
        conn.close()
        return out

    @staticmethod
    def _canon_tag(conn, name: str) -> str | None:
        """Существующее имя тега, совпадающее с name без учёта регистра.

        Сравнение в Python через casefold: SQLite NOCASE не сворачивает
        кириллицу, и «Отпуск»/«отпуск» были бы разными тегами. Точное
        совпадение приоритетнее. Тегов немного, перебор дёшев.
        """
        folded = (name or "").strip().casefold()
        found = None
        for (n,) in conn.execute("SELECT name FROM tags"):
            if n == name:
                return n
            if found is None and n.casefold() == folded:
                found = n
        return found

    def add_tag(self, name: str) -> str:
        """Создать тег; возвращает фактическое имя (существующее, если такой уже есть)."""
        name = (name or "").strip()
        if not name:
            return ""
        conn = self._conn()
        real = self._canon_tag(conn, name) or name
        conn.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (real,))
        conn.commit()
        conn.close()
        return real

    def rename_tag(self, old: str, new: str) -> str:
        """Переименовать тег; при конфликте имён — слияние (как в Picasa).

        Смена только регистра («Foo» → «foo») — обычное переименование, а не
        слияние: раньше тег сам с собой «сливался» и вместе с назначениями
        удалялся.
        """
        new = (new or "").strip()
        conn = self._conn()
        old_real = self._canon_tag(conn, old) or old
        if not new or new == old_real:
            conn.close()
            return old_real
        # другой существующий тег с таким именем (сам переименовываемый не считается)
        folded = new.casefold()
        target = None
        for (n,) in conn.execute("SELECT name FROM tags"):
            if n != old_real and n.casefold() == folded:
                target = n
                break
        if target is not None:
            # слияние: назначения переносятся на существующий тег, старый удаляется
            real = target
            conn.execute(
                "INSERT OR IGNORE INTO photo_tags(path, tag) "
                "SELECT path, ? FROM photo_tags WHERE tag = ?",
                (real, old_real),
            )
            conn.execute("DELETE FROM photo_tags WHERE tag = ?", (old_real,))
            conn.execute("DELETE FROM tags WHERE name = ?", (old_real,))
        else:
            real = new
            conn.execute("UPDATE tags SET name = ? WHERE name = ?", (new, old_real))
            conn.execute("UPDATE photo_tags SET tag = ? WHERE tag = ?", (new, old_real))
        conn.commit()
        conn.close()
        return real

    def delete_tag(self, name: str):
        """Удалить тег и все его назначения."""
        conn = self._conn()
        real = self._canon_tag(conn, name)
        if real is not None:
            conn.execute("DELETE FROM photo_tags WHERE tag = ?", (real,))
            conn.execute("DELETE FROM tags WHERE name = ?", (real,))
        conn.commit()
        conn.close()

    def apply_tags(self, paths: list[str], add=(), remove=()):
        """Назначить/снять теги у фото; несуществующие теги при назначении создаются."""
        if not paths:
            return
        conn = self._conn()
        for t in add:
            t = (t or "").strip()
            if not t:
                continue
            real = self._canon_tag(conn, t) or t
            conn.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (real,))
            conn.executemany(
                "INSERT OR IGNORE INTO photo_tags(path, tag) VALUES(?,?)",
                [(p, real) for p in paths],
            )
        for t in remove:
            real = self._canon_tag(conn, (t or "").strip())
            if real is None:
                continue  # такого тега нет — снимать нечего (и создавать его незачем)
            conn.executemany(
                "DELETE FROM photo_tags WHERE path=? AND tag = ?",
                [(p, real) for p in paths],
            )
        conn.commit()
        conn.close()

    def tagged_folder_counts(self) -> dict[str, int]:
        """Папки с помеченными фото и число таких фото в каждой."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT photos.folder AS folder, COUNT(DISTINCT photos.path) AS n "
                "FROM photo_tags JOIN photos ON photos.path=photo_tags.path "
                "GROUP BY photos.folder"
            ).fetchall()
            return {r["folder"]: int(r["n"]) for r in rows}
        finally:
            conn.close()

    def tags_for_photo(self, path: str) -> list[str]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT pt.tag AS name FROM photo_tags pt "
            "JOIN tags t ON t.name = pt.tag COLLATE NOCASE "
            "WHERE pt.path = ?",
            (_norm(path),),
        ).fetchall()
        conn.close()
        # SQLite NOCASE не сворачивает кириллицу — сортируем в Python
        return sorted((r["name"] for r in rows), key=str.lower)

    def photos_with_tag(self, tag: str, sort: str = "name", reverse: bool = False, exts=None, min_rating: int = 0) -> list[dict]:
        if sort == "name":
            order = f"p.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        elif sort == "date":
            order = f"p.mtime {'DESC' if reverse else 'ASC'}, p.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        elif sort == "size":
            order = f"p.size {'DESC' if reverse else 'ASC'}, p.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        else:
            order = "p.name COLLATE NOCASE ASC"
        where = "pt.tag = ? COLLATE NOCASE"
        params: list = [tag]
        if exts is not None:
            clause, ext_params = self._ext_clause(exts, "p.name")
            where += f" AND {clause}"
            params.extend(ext_params)
        rating = int(min_rating or 0)
        if rating > 0:
            where += (" AND EXISTS(SELECT 1 FROM photo_ratings pr "
                      "WHERE pr.path = p.path AND pr.stars >= ?)")
            params.append(rating)
        conn = self._conn()
        rows = conn.execute(
            f"SELECT p.path, p.folder, p.name, p.size, p.mtime, p.thumb, p.duration, "
            f"(SELECT group_concat(t2.tag, '|') FROM photo_tags t2 WHERE t2.path=p.path) AS tags "
            f"FROM photos p JOIN photo_tags pt ON pt.path = p.path "
            f"WHERE {where} ORDER BY {order}",
            params,
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def photos_with_any_tag(
        self, sort: str = "name", reverse: bool = False, exts=None, min_rating: int = 0,
        folder: str | None = None, subtree: bool = True,
    ) -> list[dict]:
        """Все фото, у которых есть хотя бы один тег (пункт «Все теги»).

        folder ограничивает выборку папкой; subtree=True (по умолчанию для
        панели «Папки с тегами») включает вложенные папки.
        """
        if sort == "name":
            order = f"p.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        elif sort == "date":
            order = f"p.mtime {'DESC' if reverse else 'ASC'}, p.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        elif sort == "size":
            order = f"p.size {'DESC' if reverse else 'ASC'}, p.name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        else:
            order = "p.name COLLATE NOCASE ASC"
        where = "EXISTS(SELECT 1 FROM photo_tags pt WHERE pt.path = p.path)"
        params: list = []
        if exts is not None:
            clause, ext_params = self._ext_clause(exts, "p.name")
            where += f" AND {clause}"
            params.extend(ext_params)
        rating = int(min_rating or 0)
        if rating > 0:
            where += (" AND EXISTS(SELECT 1 FROM photo_ratings pr "
                      "WHERE pr.path = p.path AND pr.stars >= ?)")
            params.append(rating)
        conn = self._conn()
        try:
            if folder is not None:
                if subtree:
                    subs = self._subtree_folder_paths(conn, folder)
                    marks = ",".join("?" for _ in subs)
                    where += f" AND p.folder IN ({marks})"
                    params.extend(subs)
                else:
                    where += " AND p.folder = ?"
                    params.append(_norm(folder))
            rows = conn.execute(
                f"SELECT p.path, p.folder, p.name, p.size, p.mtime, p.thumb, p.duration, "
                f"(SELECT group_concat(t2.tag, '|') FROM photo_tags t2 WHERE t2.path=p.path) AS tags "
                f"FROM photos p WHERE {where} ORDER BY {order}",
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def tag_counts_for(self, paths: list[str], chunk: int = 500) -> dict[str, int]:
        """Сколько фото из списка помечено каждым тегом (для диалога).

        Список режется на порции: у SQLite есть лимит числа параметров
        запроса, а выделить можно и десятки тысяч фото.
        """
        if not paths:
            return {}
        counts: dict[str, int] = {}
        conn = self._conn()
        for i in range(0, len(paths), chunk):
            part = list(paths[i:i + chunk])
            marks = ",".join("?" * len(part))
            for r in conn.execute(
                f"SELECT tag, COUNT(*) AS n FROM photo_tags "
                f"WHERE path IN ({marks}) GROUP BY tag",
                part,
            ):
                counts[r["tag"]] = counts.get(r["tag"], 0) + r["n"]
        conn.close()
        return counts

