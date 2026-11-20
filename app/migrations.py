"""Версионированная система миграций БД (T4.4).

Миграции — Python-классы с методом up(conn). Каждая миграция
оборачивается в отдельную транзакцию; при ошибке — откат только этой миграции.
Метаданные хранятся в schema_migrations, а также в PRAGMA user_version
(для совместимости с базами, созданными до появления этого механизма).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class Migration:
    version: int
    name: str
    up: Callable[[sqlite3.Connection], None]
    down: Callable[[sqlite3.Connection], None] | None = None


class MigrationRunner:
    def __init__(self, conn: sqlite3.Connection, db_path: str):
        self.conn = conn
        self.db_path = db_path
        self._ensure_table()

    def _ensure_table(self):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL)"
        )
        self.conn.commit()

    def current_version(self) -> int:
        """Учитываем и новую таблицу, и старый PRAGMA user_version."""
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version),0) FROM schema_migrations"
        ).fetchone()
        recorded = int(row[0]) if row else 0
        pragma = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        return max(recorded, pragma)

    def apply(self, migration: Migration):
        if migration.version <= self.current_version():
            return False
        try:
            self.conn.execute("BEGIN")
            migration.up(self.conn)
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                (migration.version, migration.name, int(time.time())),
            )
            self.conn.execute(f"PRAGMA user_version={migration.version}")
            self.conn.commit()
            logger.info("Миграция %d (%s) применена", migration.version, migration.name)
            return True
        except Exception:
            self.conn.rollback()
            logger.exception("Миграция %d (%s) не применена", migration.version, migration.name)
            raise

    def apply_all(self, migrations: list[Migration]) -> int:
        """Применить все миграции по порядку; вернуть число применённых."""
        applied = 0
        for migration in sorted(migrations, key=lambda m: m.version):
            if self.apply(migration):
                applied += 1
        return applied

    def rollback_to(self, version: int, backup_path: str | None = None):
        """Откат к версии — только восстановлением бэкапа.

        Выполнять откат в том же подключении опасно: часть изменений уже
        закоммичена. Вызывающая сторона должна закрыть соединения и вызвать
        ``Catalog.restore_from_backup()``.
        """
        raise RuntimeError(
            "Откат миграций выполняется восстановлением бэкапа: "
            "Catalog.restore_from_backup() (закройте соединения перед вызовом)"
        )
