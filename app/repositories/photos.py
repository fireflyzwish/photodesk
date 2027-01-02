"""Репозиторий фото (mixin для Catalog)."""

import logging
import os
import sqlite3
import time

logger = logging.getLogger(__name__)


def _pd_casefold(value):
    """Unicode-регистронезависимый ключ для LIKE (SQLite lower() только ASCII)."""
    return "" if value is None else str(value).casefold()


from app.paths import _is_under, _like_prefix, _norm
from app.repositories.base import CatalogBase


class PhotoRepositoryMixin(CatalogBase):
    # Таблицы, ключ которых — путь фото. Внешних ключей на photos у них нет,
    # поэтому перенос/удаление пути обязаны сопровождаться ручной миграцией
    # или очисткой (иначе рейтинги «воскресают», а ML-векторы остаются
    # привязанными к несуществующему файлу).
    _PHOTO_PATH_TABLES = (
        "photo_ratings",
        "ml_errors",
        "corrupted_files",
        "sim.photo_semantic",
        "sim.photo_embeddings",
        "sim.file_hashes",
    )

    @staticmethod
    def _delete_photo_dependents(conn, paths: list[str], chunk: int = 400) -> None:
        """Удалить все зависящие от пути строки для набора фото."""
        unique: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            if not raw:
                continue
            key = _norm(str(raw))
            if key not in seen:
                seen.add(key)
                unique.append(key)
        for start in range(0, len(unique), chunk):
            part = unique[start:start + chunk]
            marks = ",".join("?" for _ in part)
            for table in PhotoRepositoryMixin._PHOTO_PATH_TABLES:
                conn.execute(
                    f"DELETE FROM {table} WHERE path IN ({marks})", part
                )

    @staticmethod
    def _prune_unsupported_photos_conn(conn) -> int:
        """Удалить из каталога строки документов/неподдерживаемых файлов.

        Вызывается миграцией: после отказа от документов старые записи
        (.pdf/.docx/.txt и т.п.) не должны оставаться в ленте, поиске, хешах
        и ML-очереди. Фото и видео не затрагиваются.
        """
        from app.imaging import IMAGE_EXTS, VIDEO_EXTS

        media = IMAGE_EXTS | VIDEO_EXTS
        rows = conn.execute("SELECT path, folder, name FROM photos").fetchall()
        stale: list[tuple[str, str]] = []
        for r in rows:
            suffix = os.path.splitext(r["name"] or r["path"])[1].lower()
            if suffix not in media:
                stale.append((r["path"], r["folder"]))
        if not stale:
            return 0
        paths = [p for p, _folder in stale]
        PhotoRepositoryMixin._delete_photo_dependents(conn, paths)
        for start in range(0, len(paths), 400):
            part = paths[start:start + 400]
            conn.executemany("DELETE FROM photos WHERE path=?", [(p,) for p in part])
        folders = sorted({folder for _p, folder in stale})
        for folder in folders:
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM photos WHERE folder=?", (folder,)
            ).fetchone()["n"]
            conn.execute(
                "UPDATE folders SET photo_count=? WHERE path=?", (int(n), folder)
            )
            # быстрый скан не должен взять старый счётчик из folder_scan
            # (там могли учитываться документы) — заставим перечитать папку
            conn.execute("DELETE FROM folder_scan WHERE path=?", (folder,))
        return len(stale)

    @staticmethod
    def _migrate_photo_dependents(conn, old: str, new: str) -> None:
        """Перенести оценки/semantic/embeddings/ошибки со старого пути на новый."""
        old_n, new_n = _norm(old), _norm(new)
        if not old_n or not new_n or old_n == new_n:
            return
        for table in (
            "photo_ratings",
            "ml_errors",
            "corrupted_files",
            "sim.photo_semantic",
            "sim.photo_embeddings",
        ):
            conn.execute(
                f"UPDATE OR REPLACE {table} SET path=? WHERE path=?",
                (new_n, old_n),
            )

    def upsert_photos(self, photos: list[dict]):
        if not photos:
            return
        conn = self._conn()
        try:
            conn.executemany(
                "INSERT INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "folder=excluded.folder, name=excluded.name, "
                "size=excluded.size, mtime=excluded.mtime, "
                "width=CASE WHEN photos.size!=excluded.size OR photos.mtime!=excluded.mtime "
                "THEN NULL ELSE photos.width END, "
                "height=CASE WHEN photos.size!=excluded.size OR photos.mtime!=excluded.mtime "
                "THEN NULL ELSE photos.height END, "
                "exif_dt=CASE WHEN photos.size!=excluded.size OR photos.mtime!=excluded.mtime "
                "THEN NULL ELSE photos.exif_dt END, "
                "duration=CASE WHEN photos.size!=excluded.size OR photos.mtime!=excluded.mtime "
                "THEN NULL ELSE photos.duration END, "
                "thumb=CASE WHEN photos.size!=excluded.size OR photos.mtime!=excluded.mtime "
                "THEN NULL ELSE photos.thumb END",
                [
                    (_norm(p["path"]), _norm(p["folder"]), p["name"], p["size"], p["mtime"])
                    for p in photos
                ],
            )
            # новые файлы могут лежать в папке, которой ещё нет в folders —
            # иначе поддерево и секции её не увидят
            folders = sorted({_norm(p["folder"]) for p in photos if p.get("folder")})
            for folder in folders:
                conn.execute(
                    "INSERT OR IGNORE INTO folders(path,parent,name,photo_count) VALUES(?,?,?,0)",
                    (folder, os.path.dirname(folder), os.path.basename(folder)),
                )
                conn.execute(
                    "UPDATE folders SET photo_count=(SELECT COUNT(*) FROM photos WHERE folder=?) "
                    "WHERE path=?",
                    (folder, folder),
                )
            conn.commit()
        finally:
            conn.close()

    def sync_folder(self, folder: str, photos: list[dict], track_moves: dict | None = None) -> tuple[int, int, int]:
        """Incrementally reconcile one folder's DB rows with disk.

        Returns (added, updated, removed). Changed files get their cached
        thumb/meta invalidated; orphaned thumb files are deleted.

        ``track_moves`` (необязательный dict с ключами ``removed``/``added``)
        копит (path, size, mtime) пропавших и новых файлов, чтобы после скана
        сопоставить внешние переносы и переписать их пути в кэше дубликатов.
        """
        folder = _norm(folder)
        conn = self._conn()
        rows = conn.execute(
            "SELECT path,size,mtime,thumb FROM photos WHERE folder=?", (folder,)
        ).fetchall()
        existing = {r["path"]: (r["size"], r["mtime"], r["thumb"]) for r in rows}

        fresh, changed = [], []
        keep: set[str] = set()
        stale_thumbs: list[str] = []
        feature_entries: list[tuple] = []
        for p in photos:
            path = _norm(p["path"])
            keep.add(path)
            old = existing.get(path)
            if old is None:
                fresh.append((path, folder, p["name"], p["size"], p["mtime"]))
            elif old[0] != p["size"] or old[1] != p["mtime"]:
                changed.append((p["size"], p["mtime"], path))
                feature_entries.append((path, old[0], old[1]))
                if old[2]:
                    stale_thumbs.append(old[2])
        stale = [path for path in existing if path not in keep]
        for path in stale:
            thumb = existing[path][2]
            if thumb:
                stale_thumbs.append(thumb)
            feature_entries.append((path, existing[path][0], existing[path][1]))

        if track_moves is not None:
            rem_list = track_moves.setdefault("removed", [])
            add_list = track_moves.setdefault("added", [])
            for path in stale:
                sz, mt, _thumb = existing[path]
                if sz and mt:
                    rem_list.append((path, int(sz), int(mt)))
            fresh_set = {f[0] for f in fresh}
            for p in photos:
                path = _norm(p["path"])
                if path in fresh_set and p.get("size") and p.get("mtime"):
                    add_list.append((path, int(p["size"]), int(p["mtime"])))
        if fresh:
            conn.executemany(
                "INSERT OR IGNORE INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
                fresh,
            )
        if changed:
            conn.executemany(
                "UPDATE photos SET size=?,mtime=?,width=NULL,height=NULL,"
                "exif_dt=NULL,duration=NULL,thumb=NULL WHERE path=?",
                changed,
            )
        if stale:
            self._delete_photo_dependents(conn, stale)
            conn.executemany("DELETE FROM photos WHERE path=?", [(p,) for p in stale])
        conn.commit()
        conn.close()
        if feature_entries:
            self._forget_feature_cache(feature_entries)

        for thumb in stale_thumbs:
            if thumb and os.path.exists(thumb):
                try:
                    os.remove(thumb)
                except OSError:
                    pass
        return len(fresh), len(changed), len(stale)

    def reconcile_moved_paths(
        self,
        removed: list[tuple[str, int, int]] | None,
        added: list[tuple[str, int, int]] | None,
    ) -> dict[str, str]:
        """Сопоставить пропавшие при скане пути с появившимися и переписать кэш.

        Внешний перенос/переименование виден скану как «файл удалён + файл
        добавлен». Пара (size, mtime) при переносе сохраняется; берём только
        однозначные соответствия (ровно один старый и один новый с тем же
        ключом), чтобы не перепутать одинаковые по размеру/времени файлы.
        Обновляет пути в ``sim.duplicate_cache_groups`` и возвращает mapping.
        """
        if not removed or not added:
            return {}
        from collections import defaultdict

        rem: dict[tuple[int, int], list[str]] = defaultdict(list)
        add: dict[tuple[int, int], list[str]] = defaultdict(list)
        for path, size, mtime in removed:
            if size and mtime:
                rem[(int(size), int(mtime))].append(_norm(path))
        for path, size, mtime in added:
            if size and mtime:
                add[(int(size), int(mtime))].append(_norm(path))
        mapping: dict[str, str] = {}
        for key, olds in rem.items():
            news = add.get(key)
            if not news:
                continue
            olds_u, news_u = sorted(set(olds)), sorted(set(news))
            if len(olds_u) == 1 and len(news_u) == 1 and olds_u[0] != news_u[0]:
                mapping[olds_u[0]] = news_u[0]
        if not mapping:
            return {}
        conn = self._conn()
        try:
            for old, new in mapping.items():
                conn.execute(
                    "UPDATE sim.duplicate_cache_groups SET path=? WHERE path=?",
                    (new, old),
                )
            conn.commit()
        finally:
            conn.close()
        return mapping

    def folder_scan_state(self, root: str):
        """Состояние прошлого скана корня — для быстрого сканирования.

        Возвращает (state, children): state — путь папки → (время изменения
        папки в нс на момент скана, число фото) для папок, у которых есть и
        отметка скана, и строка в folders; children — родитель → список путей
        вложенных папок (чтобы спуститься в неизменённую папку без чтения диска).
        """
        root_n = _norm(root)
        like = _like_prefix(root_n)
        conn = self._conn()
        frows = conn.execute(
            "SELECT path,parent,photo_count FROM folders "
            "WHERE path=? OR path LIKE ? ESCAPE '!'",
            (root_n, like),
        ).fetchall()
        srows = conn.execute(
            "SELECT path,dir_mtime FROM folder_scan "
            "WHERE path=? OR path LIKE ? ESCAPE '!'",
            (root_n, like),
        ).fetchall()
        conn.close()
        mtimes = {r["path"]: r["dir_mtime"] for r in srows}
        state: dict[str, tuple[int, int]] = {}
        children: dict[str, list[str]] = {}
        for r in frows:
            if r["parent"]:
                children.setdefault(r["parent"], []).append(r["path"])
            m = mtimes.get(r["path"])
            if m is not None:
                state[r["path"]] = (m, r["photo_count"])
        return state, children

    def save_folder_scan(self, items: list[tuple[str, int]]):
        """Запомнить время изменения просканированных папок (путь, mtime в нс)."""
        if not items:
            return
        conn = self._conn()
        conn.executemany(
            "INSERT INTO folder_scan(path,dir_mtime) VALUES(?,?) "
            "ON CONFLICT(path) DO UPDATE SET dir_mtime=excluded.dir_mtime",
            [(_norm(p), int(m)) for p, m in items],
        )
        conn.commit()
        conn.close()

    def prune_missing_folders(self, root: str, keep: dict | set) -> int:
        """Delete folder rows (and their photos) under root that vanished from disk."""
        root_n = _norm(root)
        keep_n = {_norm(k) for k in keep}
        conn = self._conn()
        rows = conn.execute("SELECT path FROM folders").fetchall()
        stale = [
            r["path"]
            for r in rows
            if _is_under(r["path"], root_n) and _norm(r["path"]) not in keep_n
        ]
        feature_entries: list[tuple] = []
        for f in stale:
            rows = conn.execute(
                "SELECT path, size, mtime FROM photos WHERE folder=?", (f,)
            ).fetchall()
            photo_paths = [r["path"] for r in rows]
            feature_entries.extend(
                (r["path"], r["size"], r["mtime"]) for r in rows
            )
            if photo_paths:
                self._delete_photo_dependents(conn, photo_paths)
            conn.execute("DELETE FROM photos WHERE folder=?", (f,))
        conn.executemany("DELETE FROM folders WHERE path=?", [(f,) for f in stale])
        conn.executemany("DELETE FROM folder_scan WHERE path=?", [(f,) for f in stale])
        conn.commit()
        conn.close()
        if feature_entries:
            self._forget_feature_cache(feature_entries)
        return len(stale)

    def drop_folders(self, paths: list[str]) -> int:
        """Удалить строки папок (и их фото) по точным путям.

        Используется после удаления пустых директорий с диска: в базе
        остаются нулевые счётчики, из-за которых дерево показывало
        призрачные папки до следующего полного скана.
        """
        if not paths:
            return 0
        conn = self._conn()
        n = 0
        feature_entries: list[tuple] = []
        for p in paths:
            pn = _norm(p)
            rows = conn.execute(
                "SELECT path, size, mtime FROM photos WHERE folder=?", (pn,)
            ).fetchall()
            photo_paths = [r["path"] for r in rows]
            feature_entries.extend(
                (r["path"], r["size"], r["mtime"]) for r in rows
            )
            if photo_paths:
                self._delete_photo_dependents(conn, photo_paths)
            conn.execute("DELETE FROM photos WHERE folder=?", (pn,))
            cur = conn.execute("DELETE FROM folders WHERE path=?", (pn,))
            conn.execute("DELETE FROM folder_scan WHERE path=?", (pn,))
            n += cur.rowcount
        conn.commit()
        conn.close()
        if feature_entries:
            self._forget_feature_cache(feature_entries)
        return n

    def photo_infos(self, paths: list[str], chunk: int = 500) -> dict[str, dict]:
        """path → {path, folder, size, mtime, thumb} для заданных файлов."""
        out: dict[str, dict] = {}
        conn = self._conn()
        try:
            for s in range(0, len(paths), chunk):
                part = paths[s:s + chunk]
                marks = ",".join("?" * len(part))
                for r in conn.execute(
                    "SELECT path, folder, size, mtime, thumb, width, height, exif_dt, duration FROM photos "
                    f"WHERE path IN ({marks})",
                    part,
                ):
                    out[r["path"]] = dict(r)
        finally:
            conn.close()
        return out

    def remove_missing_photos(self, folder: str, keep_paths: set[str]):
        folder = _norm(folder)
        keep = {_norm(p) for p in keep_paths}
        conn = self._conn()
        rows = conn.execute(
            "SELECT path, size, mtime FROM photos WHERE folder=?", (folder,)
        ).fetchall()
        stale_rows = [r for r in rows if r["path"] not in keep]
        stale = [r["path"] for r in stale_rows]
        if stale:
            # чистим все производные от пути строки (в т.ч. DINOv2-векторы и
            # ML-ошибки), иначе после быстрого скана оставались бы осиротевшие
            # эмбеддинги, которые поиском ещё и подхватывались бы.
            self._delete_photo_dependents(conn, stale)
            conn.executemany("DELETE FROM photos WHERE path=?", [(p,) for p in stale])
            conn.commit()
        conn.close()
        if stale_rows:
            self._forget_feature_cache(
                [(r["path"], r["size"], r["mtime"]) for r in stale_rows]
            )

    def update_photo_meta(self, path: str, width, height, exif_dt, thumb, duration=None):
        conn = self._conn()
        conn.execute(
            "UPDATE photos SET width=?, height=?, exif_dt=?, thumb=?, "
            "duration=COALESCE(?, duration) WHERE path=?",
            (width, height, exif_dt, thumb, duration, _norm(path)),
        )
        conn.commit()
        conn.close()

    def update_photo_stat(self, path: str, size: int, mtime: int):
        conn = self._conn()
        conn.execute(
            "UPDATE photos SET size=?, mtime=? WHERE path=?",
            (size, mtime, _norm(path)),
        )
        conn.commit()
        conn.close()

    def update_photo_dimensions(self, path: str, width: int, height: int):
        """Сохранить разрешение фото (если его ещё не было в базе)."""
        conn = self._conn()
        conn.execute(
            "UPDATE photos SET width=COALESCE(width, ?), height=COALESCE(height, ?) "
            "WHERE path=?",
            (width, height, _norm(path)),
        )
        conn.commit()
        conn.close()

    def remove_photo(self, path: str) -> str | None:
        """Delete one photo row; return its cached thumb file to unlink."""
        path_n = _norm(path)
        conn = self._conn()
        row = conn.execute(
            "SELECT path, folder, thumb, size, mtime FROM photos WHERE path=?", (path_n,)
        ).fetchone()
        thumb = row["thumb"] if row else None
        actual_path = row["path"] if row else path_n
        feature_entry = (
            actual_path,
            row["size"] if row else None,
            row["mtime"] if row else None,
        )
        self._delete_photo_dependents(conn, [actual_path, path_n])
        conn.execute("DELETE FROM photos WHERE path=?", (actual_path,))
        if row is not None:
            # пересчитываем, а не вычитаем: повторное удаление/рассинхрон
            # счётчика не должен уводить photo_count в минус
            folder = row["folder"] or os.path.dirname(actual_path)
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM photos WHERE folder=?", (folder,)
            ).fetchone()["n"]
            conn.execute(
                "UPDATE folders SET photo_count=? WHERE path=?", (n, folder)
            )
        conn.commit()
        conn.close()
        self._forget_feature_cache([feature_entry])
        return thumb

    def remove_photos(self, paths: list[str]) -> list[str]:
        """Delete many photo rows; return cached thumb files to unlink."""
        if not paths:
            return []
        norm = [_norm(p) for p in paths]
        conn = self._conn()
        thumbs: list[str] = []
        feature_entries: list[tuple] = []
        for i in range(0, len(norm), 500):
            chunk = norm[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT path,folder,thumb,size,mtime FROM photos WHERE path IN ({marks})", chunk
            ):
                if r["thumb"]:
                    thumbs.append(r["thumb"])
                feature_entries.append((r["path"], r["size"], r["mtime"]))
            self._delete_photo_dependents(conn, chunk)
            conn.executemany("DELETE FROM photos WHERE path=?", [(p,) for p in chunk])
            folders = {os.path.dirname(p) for p in chunk}
            for f in folders:
                n = conn.execute(
                    "SELECT COUNT(*) AS n FROM photos WHERE folder=?", (f,)
                ).fetchone()["n"]
                conn.execute(
                    "UPDATE folders SET photo_count=? WHERE path=?", (n, f)
                )
        conn.commit()
        conn.close()
        if feature_entries:
            self._forget_feature_cache(feature_entries)
        return thumbs

    def clear_thumb_references(self, thumbs: list[str], chunk: int = 400) -> int:
        """Сбросить photos.thumb для удалённых файлов кэша (ширина/EXIF остаются)."""
        keys = [_norm(t) for t in thumbs if t]
        if not keys:
            return 0
        conn = self._conn()
        changed = 0
        try:
            for start in range(0, len(keys), chunk):
                part = keys[start:start + chunk]
                marks = ",".join("?" for _ in part)
                cur = conn.execute(
                    f"UPDATE photos SET thumb=NULL WHERE thumb IN ({marks})", part
                )
                changed += cur.rowcount
            conn.commit()
        finally:
            conn.close()
        return changed

    def referenced_thumbs(self) -> set[str]:
        """Все пути файлов миниатюр, на которые ссылается каталог."""
        conn = self._conn()
        try:
            return {
                r["thumb"]
                for r in conn.execute(
                    "SELECT thumb FROM photos WHERE thumb IS NOT NULL"
                )
                if r["thumb"]
            }
        finally:
            conn.close()

    def move_photos(self, moves: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Update catalog rows for files moved on disk.

        ``moves`` — список (old_path, new_path). Для каждого старого пути
        строка photos переносится: обновляются path/folder/name; закэшированная
        миниатюра сбрасывается (файл остаётся, но привязка к пути новая —
        миниатюра пересоздаётся лениво). Счётчики папок-источников и целей
        пересчитываются. Устойчиво к «database is locked» (параллельная
        синхронизация каталога в фоне): запись повторяется с паузой, и после
        commit проверяется, что строки по новым путям действительно есть —
        иначе исключение, а не «молчаливое» расхождение каталога с диском.
        Возвращает [(old, thumb)] для старых строк, у которых была закэшированная
        миниатюра (можно не удалять — путь другой).
        """
        if not moves:
            return []
        norm_moves = [(_norm(o), _norm(n)) for o, n in moves]
        old_meta = self.photo_infos([old for old, _new in norm_moves])
        last_exc: Exception | None = None
        result_thumbs: list[tuple[str, str]] = []
        for attempt in range(3):
            try:
                result_thumbs = self._apply_moves(norm_moves)
            except sqlite3.OperationalError as exc:
                # «database is locked» и пр. — фоновая синхронизация держит
                # запись; файлы уже на новом месте, каталог обязан догнать
                last_exc = exc
                time.sleep(0.4 * (attempt + 1))
                continue
            # пост-условие: каждая новая строка должна существовать в БД
            missing = self._missing_moved(norm_moves)
            if not missing:
                entries = []
                for old, _new in norm_moves:
                    info = old_meta.get(old) or {}
                    entries.append((old, info.get("size"), info.get("mtime")))
                self._forget_feature_cache(entries)
                return result_thumbs
            last_exc = sqlite3.OperationalError(
                f"строки каталога не обновились: {len(missing)} из {len(norm_moves)}"
            )
            time.sleep(0.4 * (attempt + 1))
        raise last_exc or sqlite3.OperationalError("запись каталога не удалась")

    def _apply_moves(self, norm_moves: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Одна попытка записи переносов (перенос строк + пересчёт счётчиков).

        Возвращает список ``(старый_путь, путь_к_закэшированной_миниатюре)``
        для строк, у которых была закэшированная миниатюра (её файл можно
        удалить вызывающей стороной).
        """
        conn = self._conn()
        moved_thumbs: list[tuple[str, str]] = []
        try:
            touched: set[str] = set()
            for old, new in norm_moves:
                row = self._find_photo_row(conn, old)
                folder = os.path.dirname(new)
                name = os.path.basename(new)
                if row is None:
                    # строки по старому пути нет: либо её не было, либо это
                    # повторная попытка (строка уже переехала) — не затирать
                    # существующую запись нулевыми size/mtime
                    if self._find_photo_row(conn, new) is None:
                        conn.execute(
                            "INSERT OR REPLACE INTO photos(path,folder,name,size,mtime) "
                            "VALUES(?,?,?,?,?)",
                            (new, folder, name, 0, 0),
                        )
                else:
                    thumb = row["thumb"] if "thumb" in row.keys() else None
                    if thumb:
                        moved_thumbs.append((old, thumb))
                    # ключ UPDATE — фактический путь строки: совпадение могло
                    # найтись по другому регистру/форме (8.3 ↔ длинной)
                    conn.execute(
                        "UPDATE photos SET path=?, folder=?, name=?, thumb=NULL "
                        "WHERE path=?",
                        (new, folder, name, row["path"]),
                    )
                    # кэш хешей — по содержимому и размеру/mtime (rename их сохраняет),
                    # переносим, чтобы не хешировать файл заново
                    conn.execute("DELETE FROM sim.file_hashes WHERE path=?", (new,))
                    conn.execute(
                        "UPDATE sim.file_hashes SET path=? WHERE path=?",
                        (new, row["path"]),
                    )
                    self._migrate_photo_dependents(conn, row["path"], new)
                    # Кэш дубликатов тоже привязан к путям: после переноса
                    # группы должны ссылаться на новый путь (иначе грузятся
                    # старые пути, которых уже нет в каталоге).
                    conn.execute(
                        "UPDATE sim.duplicate_cache_groups SET path=? WHERE path=?",
                        (new, row["path"]),
                    )
                touched.add(os.path.dirname(old))
                touched.add(folder)
            # пересчитать photo_count для всех затронутых папок
            for f in touched:
                n = conn.execute(
                    "SELECT COUNT(*) AS n FROM photos WHERE folder=?", (f,)
                ).fetchone()["n"]
                conn.execute("UPDATE folders SET photo_count=? WHERE path=?", (n, f))
            conn.commit()
        finally:
            conn.close()
        return moved_thumbs

    @staticmethod
    def _path_candidates(path: str) -> list[str]:
        """Варианты записи пути для поиска строки каталога.

        QUrl.toLocalFile()/источники путей могут дать другой регистр диска
        либо 8.3-короткое имя (C:\\Users\\USERNA~1\\...), а каталог мог быть
        записан в длинной форме — ищем по обоим вариантам.
        """
        cands = [path]
        rp = os.path.realpath(path)
        if rp != path:
            cands.append(rp)
        return cands

    @staticmethod
    def _find_photo_row(conn: sqlite3.Connection, path: str):
        """Строка photos по пути с учётом регистра/формы записи пути."""
        for cand in PhotoRepositoryMixin._path_candidates(path):
            row = conn.execute(
                "SELECT * FROM photos WHERE path=?", (cand,)
            ).fetchone()
            if row is not None:
                return row
            row = conn.execute(
                "SELECT * FROM photos WHERE path=? COLLATE NOCASE", (cand,)
            ).fetchone()
            if row is not None:
                return row
        # COLLATE NOCASE в SQLite сворачивает только ASCII: для кириллицы и
        # других не-ASCII символов регистронезависимый поиск не работает.
        # Fallback нужен только при промахе точного поиска (реальные переносы
        # почти всегда находятся выше), поэтому полный проход допустим.
        folded = _norm(path).casefold()
        for row in conn.execute("SELECT * FROM photos"):
            if _norm(row["path"]).casefold() == folded:
                return row
        return None

    def _missing_moved(self, norm_moves: list[tuple[str, str]]) -> list[str]:
        """Новые пути, которых нет в каталоге после записи (пусто = всё ок)."""
        conn = self._conn()
        try:
            missing = []
            for _, new in norm_moves:
                if self._find_photo_row(conn, new) is None:
                    missing.append(new)
            return missing
        finally:
            conn.close()

    def get_photos(self, folder: str, sort: str = "name", reverse: bool = False, exts=None) -> list[dict]:
        if sort == "name":
            order = f"name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        elif sort == "date":
            order = f"mtime {'DESC' if reverse else 'ASC'}, name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, path"
        elif sort == "size":
            order = f"size {'DESC' if reverse else 'ASC'}, name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, path"
        else:
            order = "name COLLATE NOCASE ASC"
        where = "folder=?"
        params: list = [_norm(folder)]
        if exts is not None:
            clause, ext_params = self._ext_clause(exts)
            where += f" AND {clause}"
            params.extend(ext_params)
        conn = self._conn()
        rows = conn.execute(
            f"SELECT * FROM photos WHERE {where} ORDER BY {order}",
            params,
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_photo(self, path: str) -> dict | None:
        """Ленивый fetch одной записи фото по пути (для оптимизации памяти)."""
        conn = self._conn()
        row = conn.execute("SELECT * FROM photos WHERE path=?", (_norm(path),)).fetchone()
        conn.close()
        return dict(row) if row is not None else None

    def get_photos_subtree(self, folder: str, sort: str = "name", reverse: bool = False, exts=None, min_rating: int = 0) -> list[dict]:
        """Все фото папки и всех вложенных папок (Picasa-секция).

        Прежний вариант ``WHERE folder=? OR folder LIKE ? ORDER BY name``
        делал полный скан всей таблицы photos (900к+ строк) на каждую папку:
        OR с LIKE не даёт использовать индекс, а ORDER BY — сортировку.
        Папки поддерева берём из маленькой таблицы folders, а фото — по индексу
        по папке. Порядок тот же, что у ``get_photos_subtree_page`` и у секций
        (группировка по папке, внутри — выбранная сортировка).
        """
        norm = _norm(folder)
        like = _like_prefix(folder)
        conn = self._conn()
        try:
            subfolders = [
                r[0]
                for r in conn.execute(
                    "SELECT path FROM folders WHERE path=? OR path LIKE ? ESCAPE '!'",
                    (norm, like),
                )
            ]
            # сама папка может отсутствовать в таблицы folders (пустая или новая)
            subfolders = list(dict.fromkeys(subfolders + [norm]))
            if not subfolders:
                return []
            placeholders = ",".join("?" for _ in subfolders)
            params: list = list(subfolders)
            where = f"folder IN ({placeholders})"
            if exts is not None:
                clause, ext_params = self._ext_clause(exts)
                where += f" AND {clause}"
                params.extend(ext_params)
            rate_sql, rate_params = self._rating_clause(min_rating)
            where += rate_sql
            params.extend(rate_params)
            # тот же порядок, что у постраничного чтения и у позиций секций:
            # иначе «полный» результат расходится со страницами и заголовками
            order, order_params = self._subtree_order(sort, reverse, folder)
            rows = conn.execute(
                f"SELECT * FROM photos WHERE {where} ORDER BY {order}",
                params + order_params,
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def _subtree_folder_paths(self, conn: sqlite3.Connection, folder: str) -> list[str]:
        """Папки поддерева (включая саму папку) — из лёгкой таблицы folders."""
        norm = _norm(folder)
        like = _like_prefix(folder)
        paths = [
            r[0]
            for r in conn.execute(
                "SELECT path FROM folders WHERE path=? OR path LIKE ? ESCAPE '!'",
                (norm, like),
            )
        ]
        return list(dict.fromkeys(paths + [norm]))

    @staticmethod
    def _subtree_order(sort: str, reverse: bool, root: str | None = None) -> tuple[str, list]:
        """ORDER BY поддерева: сначала группировка по папке, внутри — сортировка.

        Заголовки секций (`folder_sections`) ставятся на позицию первого фото
        прямой подпапки и считают, что до следующей секции идут фото именно
        этой папки. Если сортировать всё поддерево только по имени/дате, фото
        из разных папок перемешиваются и под заголовком оказывается «каша»
        (при этом путь каждого фото остаётся правильным). Первый ключ folder
        восстанавливает блочную структуру старой ленты, выбранная сортировка
        сохраняется внутри папки. Возвращает SQL и параметры (путь не
        подставляется строкой — он может содержать кавычки).
        """
        parts: list[str] = []
        params: list = []
        if root is not None:
            # фото самой открытой папки — первыми, как в build_folder_feed
            parts.append("(folder = ?) DESC")
            params.append(_norm(root))
        parts.append("folder COLLATE NOCASE ASC")
        if sort == "date":
            parts.append(f"mtime {'DESC' if reverse else 'ASC'}")
        elif sort == "size":
            parts.append(f"size {'DESC' if reverse else 'ASC'}")
        parts.append(f"name COLLATE NOCASE {'DESC' if reverse else 'ASC'}")
        parts.append("path")
        return ", ".join(parts), params

    def count_photos_subtree(self, folder: str, exts=None, min_rating: int = 0) -> int:
        """Число фото в поддереве (для виртуальной модели, без чтения строк).

        min_rating — учитывать только фото с оценкой не ниже порога (0 — все):
        счётчик должен соответствовать страницам, иначе виртуальная модель
        покажет «загружено X из Y» с чужим Y.
        """
        conn = self._conn()
        try:
            subfolders = self._subtree_folder_paths(conn, folder)
            placeholders = ",".join("?" for _ in subfolders)
            where = f"folder IN ({placeholders})"
            params: list = list(subfolders)
            if exts is not None:
                clause, ext_params = self._ext_clause(exts)
                where += f" AND {clause}"
                params.extend(ext_params)
            rate_sql, rate_params = self._rating_clause(min_rating)
            where += rate_sql
            params.extend(rate_params)
            return int(
                conn.execute(f"SELECT COUNT(*) FROM photos WHERE {where}", params).fetchone()[0]
            )
        finally:
            conn.close()

    def get_photos_subtree_page(
        self,
        folder: str,
        sort: str = "name",
        reverse: bool = False,
        offset: int = 0,
        limit: int = 2000,
        exts=None,
        min_rating: int = 0,
    ) -> list[dict]:
        """Одна страница поддерева, отсортированная в SQL.

        В отличие от ``get_photos_subtree`` не держит в памяти всю выборку:
        это источник для ``PhotoListModel.setVirtualSource``.
        """
        conn = self._conn()
        try:
            subfolders = self._subtree_folder_paths(conn, folder)
            placeholders = ",".join("?" for _ in subfolders)
            where = f"folder IN ({placeholders})"
            params: list = list(subfolders)
            if exts is not None:
                clause, ext_params = self._ext_clause(exts)
                where += f" AND {clause}"
                params.extend(ext_params)
            rate_sql, rate_params = self._rating_clause(min_rating)
            where += rate_sql
            params.extend(rate_params)
            order, order_params = self._subtree_order(sort, reverse, folder)
            rows = conn.execute(
                f"SELECT * FROM photos WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                params + order_params + [int(limit), max(0, int(offset))],
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def subtree_first_positions(self, folder: str, sort: str = "name", reverse: bool = False, min_rating: int = 0) -> dict[str, int]:
        """Позиция первого фото каждой папки в отсортированном поддереве.

        Считается одним запросом с оконной функцией; нужна для заголовков
        секций, чтобы не читать все строки в UI-потоке.
        """
        conn = self._conn()
        try:
            subfolders = self._subtree_folder_paths(conn, folder)
            placeholders = ",".join("?" for _ in subfolders)
            order, order_params = self._subtree_order(sort, reverse, folder)
            rate_sql, rate_params = self._rating_clause(min_rating)
            rows = conn.execute(
                f"SELECT folder, MIN(rn) AS pos FROM ("
                f"  SELECT folder, ROW_NUMBER() OVER (ORDER BY {order}) - 1 AS rn "
                f"  FROM photos WHERE folder IN ({placeholders}){rate_sql}"
                f") GROUP BY folder",
                # ORDER BY внутри SELECT стоит ДО WHERE в тексте SQL —
                # поэтому его параметр связывается первым
                order_params + list(subfolders) + rate_params,
            ).fetchall()
            return {r["folder"]: int(r["pos"]) for r in rows}
        finally:
            conn.close()

    def search_photos(
        self,
        query: str,
        sort: str = "name",
        reverse: bool = False,
        limit: int | None = None,
        offset: int = 0,
        exts=None,
        min_rating: int = 0,
    ) -> list[dict]:
        """Поиск по имени/папке/тегам. exts — разрешённые расширения: фильтр в SQL, до LIMIT.

        min_rating — показывать только фото с оценкой не ниже порога (0 — без фильтра).
        """
        if sort == "name":
            order = f"name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        elif sort == "date":
            order = f"mtime {'DESC' if reverse else 'ASC'}, name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, path"
        elif sort == "size":
            order = f"size {'DESC' if reverse else 'ASC'}, name COLLATE NOCASE {'DESC' if reverse else 'ASC'}, path"
        else:
            order = "name COLLATE NOCASE ASC"
        if exts is not None:
            ext_sql, ext_params = self._ext_clause(exts, "name")
            ext_fts, ext_fts_params = self._ext_clause(exts, "p.name")
        else:
            ext_sql, ext_params = "1", ()
            ext_fts, ext_fts_params = "1", ()

        def like_sql(alias_where: str) -> str:
            return (
                f"SELECT * FROM photos "
                f"WHERE ({alias_where}) AND {ext_sql} ORDER BY {order}"
            )

        # Короткие запросы (<3 символов) идут через LIKE-подстроку с экранированием
        # спецсимволов (например «100%» и «a_b»); длинные — через FTS5.
        conn = self._conn()
        q = (query or "").strip()
        # SQLite LIKE не сворачивает регистр кириллицы; для коротких запросов
        # (<3 символов, без trigram-FTS) и LIKE-фолбэка сравниваем через
        # Python casefold. Ведущий % всё равно не даёт использовать индекс.
        use_casefold = any(ord(ch) > 127 for ch in q)
        if use_casefold:
            conn.create_function("pd_casefold", 1, _pd_casefold)

        try:
            if not q:
                rate_sql, rate_params = self._rating_clause(min_rating)
                sql = f"SELECT * FROM photos WHERE {ext_sql}{rate_sql} ORDER BY {order}"
                params: tuple = tuple(ext_params) + tuple(rate_params)
                if limit is not None:
                    sql += " LIMIT ? OFFSET ?"
                    params = params + (limit, offset)
                rows = conn.execute(sql, params).fetchall()
            elif len(q) < 3:
                base_q = q.casefold() if use_casefold else q
                esc = base_q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                like = f"%{esc}%"
                rate_sql, rate_params = self._rating_clause(min_rating)
                name_col = "pd_casefold(name)" if use_casefold else "name"
                folder_col = "pd_casefold(folder)" if use_casefold else "folder"
                tag_col = "pd_casefold(pt.tag)" if use_casefold else "pt.tag"
                # скобки вокруг OR-группы обязательны: условие оценки
                # присоединяется через AND и не должно «съедаться» приоритетом
                sql = like_sql(
                    f"({name_col} LIKE ? ESCAPE '!' OR {folder_col} LIKE ? ESCAPE '!' "
                    "OR EXISTS(SELECT 1 FROM photo_tags pt "
                    f"          WHERE pt.path = photos.path AND {tag_col} LIKE ? ESCAPE '!')"
                    f"){rate_sql}"
                )
                params = (like, like, like) + tuple(rate_params) + ext_params
                if limit is not None:
                    sql += " LIMIT ? OFFSET ?"
                    params = params + (limit, offset)
                rows = conn.execute(sql, params).fetchall()
            else:
                phrase = '"' + q.replace('"', '') + '"'
                rate_sql_p, rate_params_p = self._rating_clause(min_rating, "p")
                sql = (
                    f"SELECT p.* FROM photos p "
                    f"JOIN photos_fts f ON f.rowid = p.rowid "
                    # FTS5 требует в левой части MATCH имя таблицы, а не алиас:
                    # `f MATCH ?` даёт "no such column: f" и поиск молча
                    # уходит в медленный LIKE-фолбэк, не используя индекс.
                    f"WHERE photos_fts MATCH ? AND {ext_fts}{rate_sql_p} "
                    f"ORDER BY {order}"
                )
                params = (phrase,) + ext_fts_params + tuple(rate_params_p)
                if limit is not None:
                    sql += " LIMIT ? OFFSET ?"
                    params = params + (limit, offset)
                try:
                    rows = conn.execute(sql, params).fetchall()
                except sqlite3.Error as exc:
                    # резерв при проблемах FTS: тот же поиск через LIKE.
                    # Ошибку логируем — иначе неисправный индекс невозможно
                    # заметить по медленному поиску на большой базе.
                    logger.warning("FTS-поиск недоступен, fallback на LIKE: %s", exc, exc_info=True)
                    base_q = q.casefold() if use_casefold else q
                    esc = base_q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                    like = f"%{esc}%"
                    rate_sql, rate_params = self._rating_clause(min_rating)
                    name_col = "pd_casefold(name)" if use_casefold else "name"
                    folder_col = "pd_casefold(folder)" if use_casefold else "folder"
                    tag_col = "pd_casefold(pt.tag)" if use_casefold else "pt.tag"
                    sql = like_sql(
                        f"({name_col} LIKE ? ESCAPE '!' OR {folder_col} LIKE ? ESCAPE '!' "
                        "OR EXISTS(SELECT 1 FROM photo_tags pt "
                        f"          WHERE pt.path = photos.path AND {tag_col} LIKE ? ESCAPE '!')"
                        f"){rate_sql}"
                    )
                    params = (like, like, like) + tuple(rate_params) + ext_params
                    if limit is not None:
                        sql += " LIMIT ? OFFSET ?"
                        params = params + (limit, offset)
                    rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def video_photo_paths(self) -> list[tuple[str, str | None]]:
        """Все видео в каталоге: [(path, thumb)]."""
        conn = self._conn()
        try:
            from app.imaging import VIDEO_EXTS
            rows = conn.execute("SELECT path, thumb FROM photos").fetchall()
            return [(r["path"], r["thumb"]) for r in rows if any(r["path"].lower().endswith(ext) for ext in VIDEO_EXTS)]
        finally:
            conn.close()

    def reset_video_thumbs(self, paths: list[str]):
        if not paths:
            return
        conn = self._conn()
        try:
            conn.executemany("UPDATE photos SET thumb=NULL WHERE path=?", [(p,) for p in paths])
            conn.commit()
        finally:
            conn.close()

    def total_photos(self) -> int:
        conn = self._conn()
        n = conn.execute("SELECT COUNT(*) AS n FROM photos").fetchone()["n"]
        conn.close()
        return n

    def get_all_photos(self, sort: str = "name", reverse: bool = False, limit: int | None = None, offset: int = 0, min_rating: int = 0) -> list[dict]:
        """Все фото базы — обзор «Назад ко всем папкам». min_rating — фильтр по оценке."""
        return self.search_photos("", sort, reverse, limit=limit, offset=offset, min_rating=min_rating)

    def iter_photo_paths(self):
        """Ленивый обход всех путей фото (без загрузки 900k dict'ов в память)."""
        conn = self._conn()
        try:
            cursor = conn.execute("SELECT path FROM photos")
            for row in cursor:
                yield row["path"]
        finally:
            conn.close()

    def get_all_photo_paths(self) -> list[dict]:
        """Все пути фото в базе: [{path}, ...] — только пути, без метаданных."""
        conn = self._conn()
        try:
            rows = conn.execute("SELECT path FROM photos").fetchall()
        finally:
            conn.close()
        return [{"path": r["path"]} for r in rows]

    def get_paths_in_scope(self, scope: str) -> list[dict]:
        """Все пути фото внутри области (папка + вложенные): [{path}, ...]."""
        scope_n = _norm(scope)
        like = _like_prefix(scope_n)
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT path FROM photos WHERE folder=? OR folder LIKE ? ESCAPE '!'",
                (scope_n, like),
            ).fetchall()
        finally:
            conn.close()
        return [{"path": r["path"]} for r in rows]

    def count_photos_by_ext(self, exts) -> int:
        """Сколько фото в базе с разрешёнными расширениями (как is_supported)."""
        clause, params = self._ext_clause(exts)
        conn = self._conn()
        try:
            return conn.execute(f"SELECT COUNT(*) FROM photos WHERE {clause}", params).fetchone()[0]
        finally:
            conn.close()

    def get_photos_by_ext(self, exts, sort: str = "name", reverse: bool = False, limit: int | None = None) -> list[dict]:
        """Фото с разрешёнными расширениями, отсортированные. Фильтр — в SQL, до LIMIT."""
        allowed = {str(e).lower().lstrip(".") for e in exts if str(e)}
        # ORDER BY по индексу (idx_photos_name/mtime/size) + фильтр по расширению
        # в Python: иначе LIKE '%.jpg' делает полный скан 900k строк (~5 с).
        if sort == "date":
            order_sql = f"mtime {'DESC' if reverse else 'ASC'}"
        elif sort == "size":
            order_sql = f"size {'DESC' if reverse else 'ASC'}"
        else:
            order_sql = f"name COLLATE NOCASE {'DESC' if reverse else 'ASC'}"
        conn = self._conn()
        try:
            # читаем с запасом: расширения фильтруются в Python
            fetch_limit = (limit or 1000) * 4 if limit is not None else None
            sql = f"SELECT * FROM photos ORDER BY {order_sql}"
            if fetch_limit is not None:
                sql += f" LIMIT {int(fetch_limit)}"
            rows = [dict(r) for r in conn.execute(sql).fetchall()]
        finally:
            conn.close()
        out = []
        for r in rows:
            ext = os.path.splitext(str(r.get("name") or r.get("path", "")))[1].lower().lstrip(".")
            if ext in allowed:
                out.append(r)
                if limit is not None and len(out) >= limit:
                    break
        # точная сортировка (tie-break по имени) для date/size
        if sort in ("date", "size"):
            out.sort(key=lambda r: (r.get("mtime" if sort == "date" else "size", 0), str(r.get("name", "")).lower()), reverse=reverse)
            if limit is not None:
                out = out[:limit]
        return out

