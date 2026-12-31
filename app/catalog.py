import contextlib
import functools
import inspect
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from app.paths import _like_prefix, _norm  # noqa: E402,F401

# соединения, открытые внутри текущего вызова метода Catalog (см. _guard)
_tls = threading.local()

# Сериализует доступ к БД между всеми экземплярами Catalog (UI, Worker,
# HashService, поиск дубликатов), чтобы избежать «database is locked».
# Короткий busy_timeout + retry не дают зависать на 10 минут.
_db_lock = threading.RLock()


def _guard(fn, locked: bool = True):
    """Гарантирует закрытие соединений, открытых методом, даже при исключении.

    Метод открывает соединение через self._conn() и закрывает его в конце; если
    посередине вылетает исключение, соединение откатывается и закрывается.
    При «database is locked» делается несколько попыток с паузой.

    locked=False — для читающих методов: в режиме WAL читатели не блокируют
    запись, и держать общий замок на чтение значило бы заставлять UI ждать
    долгих операций (сканирования, хеширования).
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        outer = getattr(_tls, "open", None)
        last_exc: Exception | None = None
        with _db_lock if locked else contextlib.nullcontext():
            for attempt in range(3):
                mine: list[sqlite3.Connection] = []
                _tls.open = mine
                try:
                    return fn(*args, **kwargs)
                except sqlite3.OperationalError as exc:
                    # Повторять имеет смысл только при конкуренции за БД.
                    # «no such column»/«syntax error» — программная ошибка:
                    # три попытки лишь маскируют её и задерживают на 150 мс.
                    text = str(exc).lower()
                    if "locked" not in text and "busy" not in text:
                        raise
                    last_exc = exc
                except BaseException:
                    raise
                finally:
                    for c in mine:
                        try:
                            c.rollback()
                        except sqlite3.Error:
                            pass
                    for c in mine:
                        try:
                            c.close()
                        except sqlite3.Error:
                            pass
                    _tls.open = outer
                if attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                if last_exc is not None:
                    raise last_exc

    return wrapper


from app.repositories.duplicate_cache import DuplicateCacheRepositoryMixin  # noqa: E402
from app.repositories.embeddings import EmbeddingRepositoryMixin  # noqa: E402
from app.repositories.folders import FolderRepositoryMixin  # noqa: E402
from app.repositories.hashes import HashRepositoryMixin  # noqa: E402
from app.repositories.ml_errors import MlErrorRepositoryMixin  # noqa: E402
from app.repositories.photos import PhotoRepositoryMixin  # noqa: E402
from app.repositories.ratings import RatingRepositoryMixin  # noqa: E402
from app.repositories.roots import RootRepositoryMixin  # noqa: E402
from app.repositories.semantic import SemanticRepositoryMixin  # noqa: E402
from app.repositories.tags import TagRepositoryMixin  # noqa: E402

logger = logging.getLogger(__name__)

# Схема вложенной БД: все «тяжёлые» и необязательные для библиотеки таблицы
# (кеш хешей, семантика, кэш результатов поиска дубликатов) живут отдельно.
# Библиотека (папки/фото/теги) остаётся в catalog.db, поэтому её можно
# переносить/бэкапить без гигабайтов кеша.
SIM_SCHEMA = "sim"

# Таблицы, которые исторически лежали в catalog.db и переезжают в similarity.db.
_SIM_TABLES = (
    "file_hashes",
    "photo_semantic",
    "duplicate_cache_meta",
    "duplicate_cache_groups",
)
# Сколько строк копировать за одну транзакцию при миграции.
_SIM_MIGRATE_BATCH = 10_000
# Версия схемы similarity.db (хранится в её собственном PRAGMA user_version).
_SIM_SCHEMA_VERSION = 2
# Ограничение размера WAL после checkpoint/truncate: без него WAL в WAL-режиме
# способен разрастись до гигабайтов (SQLite переиспользует файл, но не уменьшает).
WAL_SIZE_LIMIT_BYTES = 128 * 1024 * 1024


class Catalog(PhotoRepositoryMixin, DuplicateCacheRepositoryMixin, HashRepositoryMixin, FolderRepositoryMixin, RootRepositoryMixin, TagRepositoryMixin, RatingRepositoryMixin, MlErrorRepositoryMixin, SemanticRepositoryMixin, EmbeddingRepositoryMixin):
    def __init__(self, db_path: Path, similarity_path: Path | None = None):
        self.db_path = str(db_path)
        if similarity_path is None:
            # По умолчанию — отдельный файл рядом с библиотекой. Имя зависит
            # от имени catalog-файла, чтобы несколько независимых баз в одной
            # папке (тесты, вспомогательные каталоги) не делили общий кеш.
            # Приложение передаёт явный путь <data>/similarity/similarity.db.
            similarity_path = Path(db_path).with_name(
                Path(db_path).stem + "_similarity.db"
            )
        self.similarity_path = str(similarity_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        Path(self.similarity_path).parent.mkdir(parents=True, exist_ok=True)
        self._ensure_similarity_schema()
        # Отложенная оптимизация после миграции: флаг живёт на диске, чтобы
        # пережить краш до срабатывания фонового таймера VACUUM.
        self._vacuum_flag = Path(self.db_path).parent / "vacuum_pending.flag"
        self._needs_vacuum = self._vacuum_flag.exists()
        conn = self._conn()
        try:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS folders(
                    path TEXT PRIMARY KEY,
                    parent TEXT,
                    name TEXT NOT NULL,
                    photo_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS photos(
                    path TEXT PRIMARY KEY,
                    folder TEXT NOT NULL,
                    name TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime INTEGER NOT NULL,
                    width INTEGER,
                    height INTEGER,
                    exif_dt TEXT,
                    thumb TEXT,
                    duration INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_photos_size ON photos(size);
                CREATE INDEX IF NOT EXISTS idx_photos_name ON photos(name COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_photos_mtime ON photos(mtime);
                CREATE INDEX IF NOT EXISTS idx_photos_folder_name ON photos(folder, name COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_photos_folder_mtime ON photos(folder, mtime);
                CREATE INDEX IF NOT EXISTS idx_photos_path_nocase ON photos(path COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS photo_ratings(
                    path TEXT PRIMARY KEY,
                    stars INTEGER NOT NULL CHECK(stars BETWEEN 1 AND 10),
                    updated INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent);
                CREATE TABLE IF NOT EXISTS corrupted_files(
                    path TEXT PRIMARY KEY,
                    detected_at INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS roots(
                    path TEXT PRIMARY KEY,
                    mode TEXT NOT NULL DEFAULT 'always'
                );
                CREATE TABLE IF NOT EXISTS folder_scan(
                    path TEXT PRIMARY KEY,
                    dir_mtime INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tags(
                    name TEXT PRIMARY KEY COLLATE NOCASE
                );
                CREATE TABLE IF NOT EXISTS photo_tags(
                    path TEXT NOT NULL REFERENCES photos(path)
                        ON UPDATE CASCADE ON DELETE CASCADE,
                    tag TEXT NOT NULL COLLATE NOCASE,
                    PRIMARY KEY(path, tag)
                );
                CREATE INDEX IF NOT EXISTS idx_photo_tags_tag ON photo_tags(tag);
                """
            )
            conn.commit()
            # Бэкап перед ЛЮБОЙ отложенной перестройкой схемы, а не только до v7:
            # миграции идут до v10, а _migrate_similarity() DROP-ает legacy-таблицы
            # даже на свежей версии. Миграции без копии БД не запускаем.
            from app.migrations import MigrationRunner

            runner = MigrationRunner(conn, self.db_path)
            migrations = self._migrations()
            need_backup = runner.current_version() < max((m.version for m in migrations), default=0)
            if not need_backup:
                need_backup = any(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone()
                    for table in _SIM_TABLES
                )
            if need_backup:
                try:
                    self.backup()
                except Exception:
                    logger.warning("pre-migration backup failed", exc_info=True)
            runner.apply_all(migrations)
            self._migrate_similarity(conn)
            self._ensure_fts(conn)
        finally:
            conn.close()

    def _ensure_similarity_schema(self):
        """Создать/дополнить similarity.db (независимо от catalog.db)."""
        conn = sqlite3.connect(self.similarity_path)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT_BYTES}")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS file_hashes(
                    path TEXT PRIMARY KEY,
                    size INTEGER NOT NULL,
                    mtime INTEGER NOT NULL,
                    sha256 TEXT,
                    dhash TEXT,
                    block_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS photo_semantic(
                    path TEXT PRIMARY KEY,
                    phash TEXT,
                    embedding BLOB,
                    exif_dt REAL,
                    mtime INTEGER,
                    emb_ver INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_photo_semantic_phash
                    ON photo_semantic(phash);
                CREATE TABLE IF NOT EXISTS duplicate_cache_meta(
                    scope TEXT NOT NULL,
                    threshold INTEGER NOT NULL,
                    features_on INTEGER NOT NULL,
                    sig_count INTEGER NOT NULL,
                    sig_sum_size INTEGER NOT NULL,
                    sig_min_mtime INTEGER NOT NULL,
                    sig_max_mtime INTEGER NOT NULL,
                    PRIMARY KEY(scope, threshold, features_on)
                );
                CREATE TABLE IF NOT EXISTS duplicate_cache_groups(
                    scope TEXT NOT NULL,
                    threshold INTEGER NOT NULL,
                    features_on INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    similarity REAL
                );
                CREATE INDEX IF NOT EXISTS idx_dup_cache_lookup
                    ON duplicate_cache_groups(scope, threshold, features_on, kind, group_id);
                CREATE TABLE IF NOT EXISTS photo_embeddings(
                    path TEXT NOT NULL,
                    space TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    mtime INTEGER NOT NULL DEFAULT 0,
                    embedding BLOB NOT NULL,
                    PRIMARY KEY(path, space, model_id, model_version)
                );
                CREATE INDEX IF NOT EXISTS idx_embeddings_space
                    ON photo_embeddings(space, model_version);
                """
            )
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if ver < _SIM_SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={_SIM_SCHEMA_VERSION}")
            conn.commit()
        finally:
            conn.close()

    def _migrate_similarity(self, conn: sqlite3.Connection):
        """Перенести старые таблицы кеша из catalog.db в similarity.db.

        Идемпотентно: строки копируются пакетами, уже существующие ключи
        пропускаются. После сверки количества строк исходные таблицы удаляются.
        VACUUM не запускаем здесь — он освободит место в фоне после старта.
        """
        legacy = [
            table
            for table in _SIM_TABLES
            if conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
        ]
        if not legacy:
            return
        logger.info("Перенос кеша в similarity.db: %s", ", ".join(legacy))
        for table in legacy:
            main_cols = [r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")]
            sim_cols = [r[1] for r in conn.execute(f"PRAGMA sim.table_info({table})")]
            cols = [c for c in sim_cols if c in main_cols]
            if not cols:
                logger.warning("Пропуск миграции %s: нет общих колонок", table)
                continue
            collist = ", ".join(f'"{c}"' for c in cols)
            marks = ",".join("?" * len(cols))
            if table == "duplicate_cache_groups":
                # У этой таблицы нет первичного ключа — при повторном запуске
                # после сбоя просто перезаписываем кеш целиком.
                conn.execute("DELETE FROM sim.duplicate_cache_groups")
                conn.commit()
            last = -1
            copied = 0
            while True:
                rows = conn.execute(
                    f"SELECT rowid, {collist} FROM main.{table} "
                    "WHERE rowid > ? ORDER BY rowid LIMIT ?",
                    (last, _SIM_MIGRATE_BATCH),
                ).fetchall()
                if not rows:
                    break
                conn.executemany(
                    f"INSERT OR REPLACE INTO sim.{table}({collist}) VALUES({marks})",
                    [tuple(r[1:]) for r in rows],
                )
                conn.commit()
                last = rows[-1][0]
                copied += len(rows)
                if copied % (10 * _SIM_MIGRATE_BATCH) == 0:
                    logger.info("  %s: %d строк", table, copied)
            expected = conn.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]
            if table == "duplicate_cache_groups":
                actual = conn.execute(
                    "SELECT COUNT(*) FROM sim.duplicate_cache_groups"
                ).fetchone()[0]
            else:
                if table == "duplicate_cache_meta":
                    key = ("scope", "threshold", "features_on")
                else:
                    key = ("path",)
                joiner = " AND ".join(f"s.{c}=m.{c}" for c in key)
                missing = conn.execute(
                    f"SELECT COUNT(*) FROM main.{table} m WHERE NOT EXISTS "
                    f"(SELECT 1 FROM sim.{table} s WHERE {joiner})"
                ).fetchone()[0]
                actual = expected - missing
            if actual != expected:
                raise RuntimeError(
                    f"Миграция {table} неполная: {actual} из {expected} строк"
                )
            conn.execute(f"DROP TABLE main.{table}")
            conn.commit()
            logger.info("  %s: перенесено %d строк", table, expected)
        self._needs_vacuum = True
        try:
            self._vacuum_flag.write_text("pending", encoding="ascii")
        except OSError:
            logger.debug("vacuum flag write failed", exc_info=True)

    @property
    def vacuum_pending(self) -> bool:
        """True, если после миграции осталось освободить место в catalog.db."""
        return self._needs_vacuum

    @property
    def features_dir(self) -> str:
        """Каталог дискового кэша ORB-признаков (рядом с similarity.db)."""
        return str(Path(self.similarity_path).parent / "features")

    def _forget_feature_cache(self, entries) -> tuple[int, int]:
        """Удалить ORB-признаки для удалённых/перемещённых/переименованных фото.

        ``entries`` — ``(path, size, mtime)`` или словари с этими полями.
        Ошибки файловой системы не должны ломать операцию с каталогом.
        """
        if not entries:
            return (0, 0)
        try:
            from app.features import remove_feature_cache_entries

            return remove_feature_cache_entries(self.features_dir, entries)
        except Exception:
            logger.debug("feature cache cleanup failed", exc_info=True)
            return (0, 0)

    def _ensure_fts(self, conn: sqlite3.Connection):
        """Создать FTS5 (trigram) для быстрого подстрочного поиска и синхронизировать."""
        # FTS-строка связана с photos.rowid: поиск по rowid — O(log n). Поиск по
        # полю path у FTS5 — полный проход, и триггеры на каждое изменение photos
        # (сканирование, теги, удаление) стоили бы O(N) на операцию.
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS photos_fts USING fts5("
            "path, name, folder, tags, tokenize='trigram')"
        )
        conn.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS photos_ai AFTER INSERT ON photos BEGIN
              INSERT OR REPLACE INTO photos_fts(rowid,path,name,folder,tags) VALUES (new.rowid,new.path,new.name,new.folder,'');
            END;
            CREATE TRIGGER IF NOT EXISTS photos_ad AFTER DELETE ON photos BEGIN
              DELETE FROM photos_fts WHERE rowid=old.rowid;
            END;
            CREATE TRIGGER IF NOT EXISTS photos_au AFTER UPDATE OF path, name, folder ON photos BEGIN
              UPDATE photos_fts SET path=new.path, name=new.name, folder=new.folder WHERE rowid=old.rowid;
            END;
            CREATE TRIGGER IF NOT EXISTS photo_tags_ai AFTER INSERT ON photo_tags BEGIN
              UPDATE photos_fts SET tags=(SELECT group_concat(tag,' ') FROM photo_tags WHERE path=new.path)
              WHERE rowid=(SELECT rowid FROM photos WHERE path=new.path);
            END;
            CREATE TRIGGER IF NOT EXISTS photo_tags_ad AFTER DELETE ON photo_tags BEGIN
              UPDATE photos_fts SET tags=(SELECT group_concat(tag,' ') FROM photo_tags WHERE path=old.path)
              WHERE rowid=(SELECT rowid FROM photos WHERE path=old.path);
            END;
            CREATE TRIGGER IF NOT EXISTS photo_tags_au AFTER UPDATE ON photo_tags BEGIN
              UPDATE photos_fts SET tags=(SELECT group_concat(tag,' ') FROM photo_tags WHERE path=new.path)
              WHERE rowid=(SELECT rowid FROM photos WHERE path=new.path);
            END;
            """
        )
        # Таблица и триггеры созданы; сами строки дозаполняются лениво
        # методом populate_fts() (может быть тяжёлым на больших базах и
        # запускается в фоне после показа окна).
        conn.commit()

    def populate_fts(self):
        """Дозаполнить FTS5-индекс недостающими строками (пакетами).

        Блокировка БД берётся на каждую пачку, а не на весь проход: иначе на
        большой базе UI-потоку неделями нечего было бы читать из каталога.
        Не обёрнут в _guard именно по этой причине (см. _apply_guards).
        """
        last = 0
        while True:
            with _db_lock:
                conn = self._conn()
                try:
                    rows = conn.execute(
                        "SELECT p.rowid AS rid, p.path, p.name, p.folder, "
                        "COALESCE((SELECT group_concat(tag,' ') FROM photo_tags pt WHERE pt.path=p.path),'') AS tags "
                        "FROM photos p WHERE p.rowid > ? AND NOT EXISTS("
                        "  SELECT 1 FROM photos_fts f WHERE f.rowid = p.rowid"
                        ") ORDER BY p.rowid LIMIT 5000",
                        (last,),
                    ).fetchall()
                    if not rows:
                        break
                    conn.executemany(
                        "INSERT OR REPLACE INTO photos_fts(rowid,path,name,folder,tags) VALUES(?,?,?,?,?)",
                        [(r["rid"], r["path"], r["name"], r["folder"], r["tags"]) for r in rows],
                    )
                    conn.commit()
                    last = rows[-1]["rid"]
                finally:
                    conn.close()
            time.sleep(0.01)  # даём ожидающим запросам UI войти между пачками

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT_BYTES}")
        # каскады photo_tags (переименование/удаление строк photos):
        # без этого PRAGMA FK — «декоративные», ON DELETE CASCADE не сработает
        conn.execute("PRAGMA foreign_keys=ON")
        # similarity.db подключается к каждому соединению: SQL репозиториев
        # обращается к её таблицам через префикс sim. (кросс-БД JOIN и
        # подзапросы работают в пределах одного соединения).
        conn.execute(f"ATTACH DATABASE ? AS {SIM_SCHEMA}", (self.similarity_path,))
        conn.execute(f"PRAGMA sim.journal_size_limit={WAL_SIZE_LIMIT_BYTES}")
        pool = getattr(_tls, "open", None)
        if pool is not None:
            pool.append(conn)
        return conn

    # ------------------------------------------------------------------ migrate

    def backup(self, dest: str | None = None, keep: int = 10) -> str:
        """Создать бэкап catalog.db и similarity.db через SQLite .backup API.

        ``keep`` — сколько последних автоматических бэкапов оставить (0 — не
        ротировать). Пользовательские ``dest`` не удаляются никогда.
        """
        auto = dest is None
        if auto:
            base = Path(self.db_path).parent / "backups"
            base.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            dest = str(base / f"catalog_{stamp}.db")
        # catalog.db
        src_conn = sqlite3.connect(self.db_path)
        dst_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dst_conn)
        finally:
            src_conn.close()
            dst_conn.close()
        # similarity.db
        try:
            # положим рядом с тем же штампом
            sim_dest = str(Path(dest).parent / (Path(dest).stem.replace("catalog", "similarity") + Path(dest).suffix))
            src_conn = sqlite3.connect(self.similarity_path)
            dst_conn = sqlite3.connect(sim_dest)
            try:
                src_conn.backup(dst_conn)
            finally:
                src_conn.close()
                dst_conn.close()
        except Exception:
            logger.warning("similarity backup failed", exc_info=True)
        if auto and keep > 0:
            try:
                removed = self.rotate_backups(keep, base)
                if removed:
                    logger.info("Удалено старых бэкапов: %d", removed)
            except Exception:
                logger.warning("backup rotation failed", exc_info=True)
        return dest

    @staticmethod
    def _replace_database(source: Path, dest: Path) -> None:
        """Атомарно подменить один SQLite-файл, убрав устаревшие WAL/SHM.

        Копирование прямо по живому файлу оставляло бы старые WAL-фреймы,
        которые применяются к уже подменённой БД, а сбой на середине kopia
        давал обрезанный файл. Здесь сначала делается checkpoint, затем
        копия во временный файл рядом и atomарный os.replace().
        """
        source = Path(source).resolve()
        dest = Path(dest).resolve()
        if not source.is_file():
            raise FileNotFoundError(str(source))
        with open(source, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise ValueError(f"не похоже на SQLite: {source}")

        # Слить WAL в основной файл до подмены. Вызывающая сторона обязана
        # остановить всех писателей — иначе checkpoint вернёт busy.
        conn = sqlite3.connect(dest, timeout=10.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            Path(str(dest) + suffix).unlink(missing_ok=True)

        tmp = dest.with_name(f"{dest.name}.restore.{os.getpid()}.tmp")
        try:
            shutil.copy2(source, tmp)
            with open(tmp, "rb") as f:
                os.fsync(f.fileno())
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

        # Подменённый файл должен открываться и проходить быструю проверку.
        check = sqlite3.connect(dest, timeout=10.0)
        try:
            result = check.execute("PRAGMA quick_check").fetchone()
            if not result or result[0] != "ok":
                raise ValueError(f"восстановленная БД повреждена: {result}")
        finally:
            check.close()

    def restore_from_backup(self, catalog_backup: str, similarity_backup: str | None = None) -> None:
        """Восстановить каталог из бэкапа (все писатели должны быть остановлены).

        ``similarity_backup`` — путь к соответствующему файлу similarity.
        Если его нет, similarity оставляется как есть.
        """
        self._replace_database(Path(catalog_backup), Path(self.db_path))
        if similarity_backup and Path(similarity_backup).is_file():
            self._replace_database(Path(similarity_backup), Path(self.similarity_path))

    def rotate_backups(self, keep: int, base: Path | None = None) -> int:
        """Удалить старые пары бэкапов, оставив ``keep`` последних.

        Трогаем только файлы вида ``catalog_<stamp>.db`` / ``similarity_<stamp>.db``.
        Чужые файлы в папке backups не удаляются никогда. Возвращает число
        удалённых пар (не файлов).
        """
        if keep <= 0:
            return 0
        base = Path(base) if base is not None else Path(self.db_path).parent / "backups"
        if not base.is_dir():
            return 0
        import re

        pattern = re.compile(r"^(catalog|similarity)_(\d{8}_\d{6})\.db$")
        stamps: dict[str, list[Path]] = {}
        for path in base.iterdir():
            match = pattern.match(path.name)
            if match and path.is_file():
                stamps.setdefault(match.group(2), []).append(path)
        if len(stamps) <= keep:
            return 0
        ordered = sorted(
            stamps.items(),
            key=lambda item: max(p.stat().st_mtime for p in item[1]),
            reverse=True,
        )
        removed = 0
        for _stamp, files in ordered[keep:]:
            for path in files:
                try:
                    path.unlink()
                except OSError:
                    logger.warning("could not remove old backup %s", path, exc_info=True)
            removed += 1
        return removed

    def integrity_check(self) -> str:
        """Быстрая проверка целостности БД (PRAGMA quick_check)."""
        try:
            conn = self._conn()
            try:
                row = conn.execute("PRAGMA quick_check").fetchone()
                return (row[0] if row else "ok")
            finally:
                conn.close()
        except Exception as exc:
            return f"error: {exc}"

    # Таблица corrupted_files и миграция 8 оставлены в схеме для совместимости
    # существующих БД: удаление функции не должно трогать данные пользователя.

    def _migrations(self):
        """Одна миграция на версию схемы (2..11), какая со своей транзакцией."""
        from app.migrations import Migration

        def add_column(table: str, column: str, ddl: str):
            def up(conn):
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                except sqlite3.OperationalError as exc:
                    # только «дубль колонки» — идемпотентность; остальные
                    # ошибки (диск, блокировка) нельзя проглатывать: иначе
                    # версия миграции пишется, а колонки нет, и откат невозможен
                    if "duplicate column name" not in str(exc).lower():
                        raise
            return up

        return [
            Migration(2, "normalize_paths", lambda c: (
                self._normalize_rows(c, "folders", ("path", "parent")),
                self._normalize_rows(c, "photos", ("path", "folder")),
            )),
            Migration(3, "photo_duration", add_column("photos", "duration", "INTEGER")),
            Migration(4, "fts_rowid", lambda c: [
                c.execute(sql) for sql in (
                    "DROP TRIGGER IF EXISTS photos_ai",
                    "DROP TRIGGER IF EXISTS photos_ad",
                    "DROP TRIGGER IF EXISTS photos_au",
                    "DROP TRIGGER IF EXISTS photo_tags_ai",
                    "DROP TRIGGER IF EXISTS photo_tags_ad",
                    "DROP TRIGGER IF EXISTS photo_tags_au",
                    "DROP TABLE IF EXISTS photos_fts",
                )
            ]),
            Migration(5, "semantic_in_similarity", lambda c: None),
            Migration(6, "embedding_version", add_column("sim.photo_semantic", "emb_ver", "INTEGER NOT NULL DEFAULT 0")),
            Migration(7, "group_similarity", add_column("sim.duplicate_cache_groups", "similarity", "REAL")),
            Migration(8, "corrupted_files", lambda c: c.execute(
                "CREATE TABLE IF NOT EXISTS corrupted_files("
                "path TEXT PRIMARY KEY, detected_at INTEGER NOT NULL, "
                "attempts INTEGER NOT NULL DEFAULT 0)"
            )),
            Migration(9, "block_sha256", add_column("sim.file_hashes", "block_sha256", "TEXT")),
            Migration(11, "photo_ratings", lambda c: c.execute(
                "CREATE TABLE IF NOT EXISTS photo_ratings("
                "path TEXT PRIMARY KEY, stars INTEGER NOT NULL CHECK(stars BETWEEN 1 AND 10), "
                "updated INTEGER NOT NULL)"
            )),
            Migration(12, "ml_errors", lambda c: c.execute(
                "CREATE TABLE IF NOT EXISTS ml_errors("
                "path TEXT PRIMARY KEY, reason TEXT NOT NULL, "
                "updated_at INTEGER NOT NULL)"
            )),
            Migration(13, "tag_color", add_column("tags", "color", "TEXT")),
            Migration(14, "drop_documents", lambda c: self._prune_unsupported_photos_conn(c)),
            Migration(15, "embedding_size", lambda c: (
                # finding 3: инвалидация кэша эмбеддингов только по mtime —
                # перезапись файла на месте с сохранением mtime отравляла бы
                # кэш вечно. Добавляем size и бэкфиллим из photos, чтобы
                # существующие векторы не переиндексировались заново.
                add_column("sim.photo_embeddings", "size", "INTEGER NOT NULL DEFAULT 0")(c),
                c.execute(
                    "UPDATE sim.photo_embeddings SET size="
                    "(SELECT size FROM photos WHERE photos.path=sim.photo_embeddings.path) "
                    "WHERE size=0"
                ),
            )),
            Migration(16, "drop_folder_index",
                      lambda c: c.execute("DROP INDEX IF EXISTS idx_photos_folder")),
        ]

    @staticmethod
    def _normalize_rows(conn, table: str, cols: tuple[str, ...]):
        where = " OR ".join(f"{c} LIKE '%/%'" for c in cols)
        rows = conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()
        set_clause = ", ".join(f"{c}=?" for c in cols)
        for r in rows:
            vals = tuple(_norm(r[c]) if r[c] else None for c in cols)
            if all(v == r[c] for v, c in zip(vals, cols, strict=False)):
                continue
            cur = conn.execute(
                f"UPDATE OR IGNORE {table} SET {set_clause} WHERE path=?", vals + (r["path"],)
            )
            if cur.rowcount == 0:
                # canonical row already exists — drop the duplicate
                conn.execute(f"DELETE FROM {table} WHERE path=?", (r["path"],))

    def optimize(self, cancel=None, on_stage=None) -> bool:
        """Оптимизация обеих БД: checkpoint WAL и VACUUM.

        VACUUM может перенумеровать rowid таблицы photos (у неё нет INTEGER
        PRIMARY KEY), поэтому после него индекс FTS пересобирается.

        ``cancel`` — вызываемый объект без аргументов: True = пользователь
        просит остановиться. Отмена возможна до/во время VACUUM (SQLite
        прерывает его с откатом, база остаётся целой). После VACUUM каталога
        индекс FTS обязан быть пересобран — отмена на этом этапе игнорируется,
        а ``on_stage("fts")`` сообщает UI, что кнопку отмены пора убрать.
        Возвращает True, если оптимизация выполнена полностью.
        """
        def cancelled() -> bool:
            return bool(cancel is not None and cancel())

        def stage(name: str):
            if on_stage is not None:
                on_stage(name)

        def interrupt() -> int:
            return 1 if cancelled() else 0

        with _db_lock:
            if cancelled():
                return False
            # Сжать старые float32-эмбеддинги в float16 и подчистить таблицу
            # ошибок ML до checkpoint: VACUUM сразу вернёт место на диск.
            try:
                self.compact_embeddings(batch_size=5000, cancel=cancel)
                self.prune_ml_errors()
            except Exception:
                logger.warning("оптимизация: компакция эмбеддингов не удалась", exc_info=True)
            stage("checkpoint")
            conn = self._conn()
            try:
                conn.execute("PRAGMA main.wal_checkpoint(TRUNCATE)")
                conn.execute("PRAGMA sim.wal_checkpoint(TRUNCATE)")
                conn.commit()
            finally:
                conn.close()

            # similarity.db — первой: её VACUUM ни от чего не зависит
            # и прерывается безопасно
            for path in (self.similarity_path, self.db_path):
                if cancelled():
                    return False
                stage("vacuum")
                conn = sqlite3.connect(path)
                try:
                    if cancel is not None:
                        conn.set_progress_handler(interrupt, 1000)
                    try:
                        conn.execute("VACUUM")
                        conn.commit()
                    except sqlite3.OperationalError as exc:
                        if "interrupt" in str(exc).lower():
                            return False
                        raise
                finally:
                    conn.close()

            # каталог уже перевакуумирован, rowid могли сдвинуться:
            # без пересборки FTS поиск начнёт врать, поэтому здесь не отменяем
            stage("fts")
            conn = self._conn()
            try:
                conn.execute("DELETE FROM photos_fts")
                conn.commit()
            finally:
                conn.close()
        self._needs_vacuum = False
        self._vacuum_flag.unlink(missing_ok=True)
        self.populate_fts()
        self.optimize_stats()
        return True

    def wal_checkpoint(self, truncate: bool = True) -> bool:
        """Слить WAL в основной файл (TRUNCATE дополнительно обрезает файл).

        Возвращает True, если обе БД (catalog + similarity) зачекпоинтились
        без busy. Не бросает исключений и не берёт общий _db_lock: отдельное
        соединение с busy_timeout=0 не блокирует UI, а при занятой БД сразу
        возвращает False (повторим позже).
        """
        mode = "TRUNCATE" if truncate else "PASSIVE"
        try:
            conn = sqlite3.connect(self.db_path, timeout=0.0)
        except sqlite3.Error:
            logger.debug("wal_checkpoint: не удалось открыть БД", exc_info=True)
            return False
        try:
            conn.execute("PRAGMA busy_timeout=0")
            conn.execute(f"ATTACH DATABASE ? AS {SIM_SCHEMA}", (self.similarity_path,))
            res = []
            for db in ("main", "sim"):
                row = conn.execute(f"PRAGMA {db}.wal_checkpoint({mode})").fetchone()
                res.append(row)
            conn.commit()
            return all(not (r and int(r[0])) for r in res)
        except sqlite3.Error:
            logger.debug("wal_checkpoint не удался", exc_info=True)
            return False
        finally:
            conn.close()

    def optimize_stats(self) -> None:
        """Обновить статистику планировщика SQLite (PRAGMA optimize)."""
        conn = self._conn()
        try:
            for db in ("main", "sim"):
                try:
                    conn.execute(f"PRAGMA {db}.optimize")
                except sqlite3.Error:
                    logger.debug("PRAGMA %s.optimize failed", db, exc_info=True)
            conn.commit()
        finally:
            conn.close()


# читающие методы: идут без общего замка (см. _guard)
_READ_PREFIXES = (
    "get_", "search_", "list_", "count_", "total_", "photo_", "photos_",
    "folder_", "subfolder_", "actual_", "hash_cache_get", "hash_cache_all",
    "hash_pending_count", "hash_queue", "scope_signature", "sha_cache",
    "referenced_thumbs", "load_duplicate_cache", "load_partial_duplicate_cache",
    "tags_for_photo",
    "tag_counts_for",
    "rating_",
)


def _apply_guards(cls):
    """Обернуть методы Catalog в _guard (кроме генераторов и служебных)."""
    skip = {
        "_conn", "_migrate", "_migrations", "_ensure_similarity_schema", "_migrate_similarity",
        "populate_fts", "optimize", "wal_checkpoint", "optimize_stats",
    }
    for name, fn in list(vars(cls).items()):
        if name in skip or (name.startswith("__") and name != "__init__"):
            continue
        if inspect.isfunction(fn) and not inspect.isgeneratorfunction(fn):
            setattr(cls, name, _guard(fn, locked=not name.startswith(_READ_PREFIXES)))


_apply_guards(Catalog)
_apply_guards(DuplicateCacheRepositoryMixin)
_apply_guards(FolderRepositoryMixin)
_apply_guards(HashRepositoryMixin)
_apply_guards(PhotoRepositoryMixin)
_apply_guards(RootRepositoryMixin)
_apply_guards(TagRepositoryMixin)
_apply_guards(RatingRepositoryMixin)
_apply_guards(MlErrorRepositoryMixin)
_apply_guards(SemanticRepositoryMixin)
_apply_guards(EmbeddingRepositoryMixin)
