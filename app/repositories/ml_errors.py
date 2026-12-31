"""Ошибки ML-индексации: какие файлы не удалось прочитать и почему."""

from __future__ import annotations

import time

from app.paths import _norm


class MlErrorRepositoryMixin:
    def record_ml_error(self, path: str, reason: str):
        """Запомнить (или обновить) причину, по которой файл не проиндексирован."""
        key = _norm(path)
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO ml_errors(path, reason, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET reason=excluded.reason, "
                "updated_at=excluded.updated_at",
                (key, str(reason)[:500], int(time.time())),
            )
            conn.commit()
        finally:
            conn.close()

    def record_ml_errors(self, items: list[tuple[str, str]]):
        """Пакетная запись ошибок ML (одна транзакция на всю пачку).

        Раньше каждая ошибка писалась отдельным INSERT+commit — на библиотеке
        с десятками битых файлов это десятки транзакций на проход."""
        if not items:
            return
        now = int(time.time())
        conn = self._conn()
        try:
            conn.executemany(
                "INSERT INTO ml_errors(path, reason, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET reason=excluded.reason, "
                "updated_at=excluded.updated_at",
                [(_norm(p), str(r)[:500], now) for p, r in items],
            )
            conn.commit()
        finally:
            conn.close()

    def clear_ml_errors(self, paths: list[str] | None = None) -> int:
        """Убрать ошибки: для списка путей или все сразу."""
        conn = self._conn()
        try:
            if paths is None:
                cur = conn.execute("DELETE FROM ml_errors")
            else:
                keys = [_norm(p) for p in paths]
                cur = conn.executemany(
                    "DELETE FROM ml_errors WHERE path=?", [(p,) for p in keys]
                )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def ml_errors(self, limit: int = 0) -> list[dict]:
        """Список ошибок, свежие сверху. limit=0 — без ограничения."""
        conn = self._conn()
        try:
            sql = "SELECT path, reason, updated_at FROM ml_errors ORDER BY updated_at DESC, path"
            params: tuple = ()
            if limit:
                sql += " LIMIT ?"
                params = (int(limit),)
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def ml_error_count(self) -> int:
        conn = self._conn()
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM ml_errors").fetchone()
            return int(row["n"]) if row is not None else 0
        finally:
            conn.close()

    def prune_ml_errors(self, keep: int = 5000, max_age_days: int | None = None) -> int:
        """Подчистить таблицу ошибок ML: оставить ``keep`` самых свежих записей.

        ``max_age_days`` дополнительно удаляет записи старше указанного числа
        дней (по updated_at). Возвращает число удалённых строк.
        """
        conn = self._conn()
        try:
            removed = 0
            if max_age_days is not None and max_age_days > 0:
                cutoff = int(time.time()) - int(max_age_days) * 86400
                cur = conn.execute(
                    "DELETE FROM ml_errors WHERE updated_at < ?", (cutoff,)
                )
                removed += max(cur.rowcount, 0)
            if keep <= 0:
                cur = conn.execute("DELETE FROM ml_errors")
                removed += max(cur.rowcount, 0)
            else:
                cur = conn.execute(
                    "DELETE FROM ml_errors WHERE path NOT IN ("
                    " SELECT path FROM ml_errors ORDER BY updated_at DESC, path LIMIT ?)",
                    (int(keep),),
                )
                removed += max(cur.rowcount, 0)
            conn.commit()
            return removed
        finally:
            conn.close()
