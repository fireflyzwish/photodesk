"""Версионированная система миграций БД (T4.4).

Миграции — Python-классы с методами up(conn) и down(conn). Применение каждой
миграции оборачивается в транзакцию; при ошибке — откат. Метаданные хранятся
в таблице schema_migrations. Откат выполняется восстановлением из бэкапа.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class Migration:
    version: int
    name: str
    up: callable
    down: callable | None = None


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
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version),0) FROM schema_migrations"
        ).fetchone()
        return int(row[0]) if row else 0

    def apply(self, migration: Migration):
        if migration.version <= self.current_version():
            return
        try:
            self.conn.execute("BEGIN")
            migration.up(self.conn)
            self.conn.execute(
                "INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                (migration.version, migration.name, int(time.time())),
            )
            self.conn.commit()
            logger.info("Миграция %d (%s) применена", migration.version, migration.name)
        except Exception:
            self.conn.rollback()
            logger.exception("Миграция %d (%s) не применена", migration.version, migration.name)
            raise

    def rollback_to(self, version: int, backup_path: str | None = None):
        """Откат к указанной версии: восстановление из бэкапа (если указан)."""
        if backup_path is None:
            raise RuntimeError("Откат требует путь к бэкапу")
        # восстановление выполняется вызывающей стороной (Catalog.restore)
        raise NotImplementedError("Используйте Catalog.restore_from_backup()")