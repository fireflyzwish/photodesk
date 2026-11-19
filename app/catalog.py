import contextlib
import functools
import os
import inspect
import logging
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
from app.repositories.folders import FolderRepositoryMixin  # noqa: E402
from app.repositories.hashes import HashRepositoryMixin  # noqa: E402
from app.repositories.photos import PhotoRepositoryMixin  # noqa: E402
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
_SIM_SCHEMA_VERSION = 1


class Catalog(PhotoRepositoryMixin, DuplicateCacheRepositoryMixin, HashRepositoryMixin, FolderRepositoryMixin, RootRepositoryMixin, TagRepositoryMixin, SemanticRepositoryMixin):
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
        # Показывается ли пользователю отложенная оптимизация после миграции
        # (таблицы вынесены в отдельный файл, но место в catalog.db ещё не
        # освобождено — VACUUM выполняется в фоне после старта окна).
        self._needs_vacuum = False
        conn = self._conn()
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
            CREATE INDEX IF NOT EXISTS idx_photos_folder ON photos(folder);
            CREATE INDEX IF NOT EXISTS idx_photos_size ON photos(size);
            CREATE INDEX IF NOT EXISTS idx_photos_name ON photos(name COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_photos_mtime ON photos(mtime);
            CREATE INDEX IF NOT EXISTS idx_photos_folder_name ON photos(folder, name COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_photos_folder_mtime ON photos(folder, mtime);
            CREATE INDEX IF NOT EXISTS idx_photos_path_nocase ON photos(path COLLATE NOCASE);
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
        # Бэкап перед миграциями (только если схема устарела) — защита от потери данных
        try:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if ver < 7:
                self.backup()
        except Exception:
            logger.warning("pre-migration backup failed", exc_info=True)
        from app.migrations import Migration, MigrationRunner

        runner = MigrationRunner(conn, self.db_path)
        runner.apply(Migration(8, "v8_all", lambda c: self._migrate(c)))
        self._migrate_similarity(conn)
        self._ensure_fts(conn)
        conn.close()

    def _ensure_similarity_schema(self):
        """Создать/дополнить similarity.db (независимо от catalog.db)."""
        conn = sqlite3.connect(self.similarity_path)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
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
                    clip_embedding BLOB,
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

    @property
    def vacuum_pending(self) -> bool:
        """True, если после миграции осталось освободить место в catalog.db."""
        return self._needs_vacuum

    @property
    def features_dir(self) -> str:
        """Каталог дискового кэша ORB-признаков (рядом с similarity.db)."""
        return str(Path(self.similarity_path).parent / "features")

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
                        "FROM photos p WHERE p.rowid > ? ORDER BY p.rowid LIMIT 5000",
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
        # каскады photo_tags (переименование/удаление строк photos):
        # без этого PRAGMA FK — «декоративные», ON DELETE CASCADE не сработает
        conn.execute("PRAGMA foreign_keys=ON")
        # similarity.db подключается к каждому соединению: SQL репозиториев
        # обращается к её таблицам через префикс sim. (кросс-БД JOIN и
        # подзапросы работают в пределах одного соединения).
        conn.execute(f"ATTACH DATABASE ? AS {SIM_SCHEMA}", (self.similarity_path,))
        pool = getattr(_tls, "open", None)
        if pool is not None:
            pool.append(conn)
        return conn

    # ------------------------------------------------------------------ migrate

    def backup(self, dest: str | None = None) -> str:
        """Создать бэкап catalog.db и similarity.db через SQLite .backup API."""
        if dest is None:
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
            sim_dest = dest.replace("catalog_", "similarity_").replace(".db", ".db")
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
        return dest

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

    def add_corrupted(self, path: str):
        import time
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO corrupted_files(path,detected_at,attempts) VALUES(?,?,0) "
                "ON CONFLICT(path) DO UPDATE SET detected_at=excluded.detected_at",
                (_norm(path), int(time.time())),
            )
            conn.commit()
        finally:
            conn.close()

    def list_corrupted(self) -> list[str]:
        conn = self._conn()
        try:
            return [r[0] for r in conn.execute("SELECT path FROM corrupted_files")]
        finally:
            conn.close()

    def remove_corrupted(self, path: str):
        conn = self._conn()
        try:
            conn.execute("DELETE FROM corrupted_files WHERE path=?", (_norm(path),))
            conn.commit()
        finally:
            conn.close()

    def increment_corrupted_attempt(self, path: str):
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE corrupted_files SET attempts = attempts + 1 WHERE path=?", (_norm(path),)
            )
            conn.commit()
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection):
        """Миграции схемы по версиям (таблицы библиотеки в catalog.db).

        v2: канонизация путей (смешанные разделители).
        v3: колонка photos.duration (длительность видео).
        v5–v7: эволюция схемы similarity.db (выполняется в её соединении;
        сами таблицы создаются в _ensure_similarity_schema).
        """
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        if ver < 2:
            self._normalize_rows(conn, "folders", ("path", "parent"))
            self._normalize_rows(conn, "photos", ("path", "folder"))
            conn.execute("PRAGMA user_version=2")
            conn.commit()
            ver = 2
        if ver < 3:
            try:
                conn.execute("ALTER TABLE photos ADD COLUMN duration INTEGER")
                conn.commit()
            except sqlite3.OperationalError:
                pass  # колонка уже есть — идемпотентно
            conn.execute("PRAGMA user_version=3")
            conn.commit()
            ver = 3
        if ver < 4:
            # FTS переведён на привязку к photos.rowid: старые таблицу и триггеры
            # сносим, _ensure_fts создаст их заново, populate_fts дозаполнит индекс
            conn.executescript(
                "DROP TRIGGER IF EXISTS photos_ai; DROP TRIGGER IF EXISTS photos_ad; "
                "DROP TRIGGER IF EXISTS photos_au; DROP TRIGGER IF EXISTS photo_tags_ai; "
                "DROP TRIGGER IF EXISTS photo_tags_ad; DROP TRIGGER IF EXISTS photo_tags_au; "
                "DROP TABLE IF EXISTS photos_fts;"
            )
            conn.execute("PRAGMA user_version=4")
            conn.commit()
            ver = 4
        if ver < 5:
            # Семантический индекс дубликатов переехал в similarity.db;
            # таблица уже создана в _ensure_similarity_schema.
            conn.execute("PRAGMA user_version=5")
            conn.commit()
            ver = 5
        if ver < 6:
            # Версия алгоритма эмбеддинга: записи со старой версией (в т.ч.
            # с embedding=NULL из-за бага mask_ratio) пересчитываются при
            # следующем поиске дубликатов.
            try:
                conn.execute(
                    "ALTER TABLE sim.photo_semantic "
                    "ADD COLUMN emb_ver INTEGER NOT NULL DEFAULT 0"
                )
                conn.commit()
            except sqlite3.OperationalError:
                pass  # колонка уже есть — идемпотентно
            conn.execute("PRAGMA user_version=6")
            conn.commit()
        if ver < 7:
            # Реальные похожести похожих групп (семантика/ORB) в кэше
            # результатов: для показа процентов и фильтрации по ползунку
            # после перезапуска приложения.
            try:
                conn.execute(
                    "ALTER TABLE sim.duplicate_cache_groups "
                    "ADD COLUMN similarity REAL"
                )
                conn.commit()
            except sqlite3.OperationalError:
                pass  # колонка уже есть — идемпотентно
            conn.execute("PRAGMA user_version=7")
            conn.commit()
            ver = 7
        if ver < 8:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS corrupted_files("
                "path TEXT PRIMARY KEY, detected_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);"
            )
            conn.execute("PRAGMA user_version=8")
            conn.commit()
            ver = 8
        if ver < 9:
            try:
                conn.execute("ALTER TABLE sim.file_hashes ADD COLUMN block_sha256 TEXT")
                conn.commit()
            except sqlite3.OperationalError:
                pass
            conn.execute("PRAGMA user_version=9")
            conn.commit()
            ver = 9
        if ver < 10:
            try:
                conn.execute("ALTER TABLE sim.photo_semantic ADD COLUMN clip_embedding BLOB")
                conn.commit()
            except sqlite3.OperationalError:
                pass
            conn.execute("PRAGMA user_version=10")
            conn.commit()
            ver = 10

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
        self.populate_fts()
        return True


# читающие методы: идут без общего замка (см. _guard)
_READ_PREFIXES = (
    "get_", "search_", "list_", "count_", "total_", "photo_", "photos_",
    "folder_", "subfolder_", "actual_", "hash_cache_get", "hash_cache_all",
    "hash_pending_count", "hash_queue", "scope_signature", "sha_cache",
    "referenced_thumbs", "load_duplicate_cache", "load_partial_duplicate_cache",
    "tags_for_photo",
    "tag_counts_for",
)


def _apply_guards(cls):
    """Обернуть методы Catalog в _guard (кроме генераторов и служебных)."""
    skip = {
        "_conn", "_migrate", "_ensure_similarity_schema", "_migrate_similarity",
        "populate_fts", "optimize",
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
_apply_guards(SemanticRepositoryMixin)
