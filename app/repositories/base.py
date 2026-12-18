"""Общая основа миксинов репозитория.

Миксины подмешиваются в Catalog, который задаёт соединение с БД (_conn) и
путь к файлу (db_path). Здесь эти имена объявлены для проверки типов; в рантайме
Catalog переопределяет их, поэтому поведение не меняется.
"""

import sqlite3


class CatalogBase:
    db_path: str

    def _conn(self) -> sqlite3.Connection:
        raise NotImplementedError

    def list_roots(self) -> list[dict]:
        raise NotImplementedError

    @staticmethod
    def _ext_clause(exts, col: str = "name") -> tuple[str, tuple]:
        """SQL-условие «имя оканчивается на одно из расширений» (без учёта регистра).

        SQLite LIKE по умолчанию не различает регистр ASCII, поэтому LOWER()
        для каждой строки не нужен — на базе в сотни тысяч фото это заметная
        экономия. Спецсимволы LIKE экранируются.
        """
        clean = sorted({str(e).lower() for e in exts if str(e)})
        if not clean:
            return "0", ()
        clause = "(" + " OR ".join(f"{col} LIKE ? ESCAPE '!'" for _ in clean) + ")"
        params = tuple(
            "%" + e.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            for e in clean
        )
        return clause, params

    @staticmethod
    def _rating_clause(min_rating: int, alias: str = "photos") -> tuple[str, list]:
        """SQL-условие «оценка не ниже min_rating» (0/отрицательное — без фильтра).

        Оценки лежат в отдельной таблице ``photo_ratings``, поэтому фильтр
        сделан через EXISTS: он использует индекс по path и не раздувает
        выборку JOIN'ом. Возвращает строку, начинающуюся с " AND ",
        чтобы её можно было дописать к готовому WHERE.
        """
        try:
            rating = int(min_rating or 0)
        except (TypeError, ValueError):
            rating = 0
        if rating <= 0:
            return "", []
        return (
            f" AND EXISTS (SELECT 1 FROM photo_ratings pr "
            f"WHERE pr.path = {alias}.path AND pr.stars >= ?)",
            [rating],
        )
