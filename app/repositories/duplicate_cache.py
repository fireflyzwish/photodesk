"""Репозиторий кэша дубликатов (mixin для Catalog)."""

from app.paths import _norm
from app.repositories.base import CatalogBase

# Виды строк частичного кэша. Отдельные от exact/similar, чтобы чекпойнты
# незавершённого поиска не смешивались с полным кэшем (в том числе со старым
# кэшем features_on=0) ни при загрузке, ни при чистке.
PARTIAL_KINDS = ("partial_exact", "partial_similar", "partial_pending")


class DuplicateCacheRepositoryMixin(CatalogBase):
    def save_duplicate_cache(
        self,
        scope: str | None,
        threshold: int,
        features_on: bool,
        signature: tuple[int, int, int, int],
        exact_groups: list[list[str]],
        similar_groups: list[list[str]],
        similar_scores: list[float | None] | None = None,
    ):
        """Сохранить результаты поиска дубликатов.

        ``similar_scores`` — реальные похожести похожих групп в процентах
        (семантика/ORB), выровненные по ``similar_groups``. Нужны для показа
        процентов и фильтрации по ползунку после перезапуска приложения.
        """
        scope_key = _norm(scope) if scope else ""
        if similar_scores is None:
            similar_scores = [None] * len(similar_groups)
        conn = self._conn()
        try:
            conn.execute(
                "DELETE FROM sim.duplicate_cache_groups WHERE scope=?", (scope_key,)
            )
            conn.execute(
                "DELETE FROM sim.duplicate_cache_meta WHERE scope=?", (scope_key,)
            )
            conn.execute(
                "INSERT INTO sim.duplicate_cache_meta(scope,threshold,features_on,"
                "sig_count,sig_sum_size,sig_min_mtime,sig_max_mtime) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    scope_key,
                    int(threshold),
                    1 if features_on else 0,
                    int(signature[0]),
                    int(signature[1]),
                    int(signature[2]),
                    int(signature[3]),
                ),
            )
            rows = []
            for kind, groups in (("exact", exact_groups), ("similar", similar_groups)):
                for gid, group in enumerate(groups):
                    score = (
                        similar_scores[gid]
                        if kind == "similar" and gid < len(similar_scores)
                        else None
                    )
                    for p in group:
                        rows.append(
                            (scope_key, int(threshold), 1 if features_on else 0,
                             kind, gid, _norm(p), score)
                        )
            if rows:
                conn.executemany(
                    "INSERT INTO sim.duplicate_cache_groups(scope,threshold,features_on,kind,group_id,path,similarity) "
                    "VALUES(?,?,?,?,?,?,?)",
                    rows,
                )
            conn.commit()
        finally:
            conn.close()

    def load_duplicate_cache(
        self,
        scope: str | None,
        threshold: int | None,
        features_on: bool,
        signature: tuple[int, int, int, int],
        allow_stale: bool = False,
        min_threshold: int = 0,
    ) -> tuple[list[list[str]], list[list[str]], bool, list[float | None]] | None:
        """Загрузить сохранённые группы дубликатов.

        ``threshold=None`` — взять кэш с любым сохранённым порогом не мягче
        ``min_threshold`` (больше бит = ниже проценты = мягче; кэш, сохранённый
        с более мягким порогом, содержит надмножество групп, и фильтрация при
        показе даст корректный результат; более строгий кэш — неполный, его
        показывать нельзя). Возвращает ``(exact_groups, similar_groups,
        cached_features, similar_scores)``, где ``similar_scores`` —
        сохранённые похожести групп в процентах (или None, если группа
        сохранена без оценки).
        """
        scope_key = _norm(scope) if scope else ""
        conn = self._conn()
        try:
            if threshold is None:
                meta = conn.execute(
                    "SELECT threshold,features_on,sig_count,sig_sum_size,"
                    "sig_min_mtime,sig_max_mtime FROM sim.duplicate_cache_meta "
                    "WHERE scope=? AND threshold>=? ORDER BY threshold DESC LIMIT 1",
                    (scope_key, int(min_threshold)),
                ).fetchone()
            else:
                meta = conn.execute(
                    "SELECT threshold,features_on,sig_count,sig_sum_size,sig_min_mtime,sig_max_mtime "
                    "FROM sim.duplicate_cache_meta WHERE scope=? AND threshold=? AND features_on=?",
                    (scope_key, int(threshold), 1 if features_on else 0),
                ).fetchone()
            if meta is None:
                return None
            saved_threshold = int(meta["threshold"])
            if (
                int(meta["sig_count"]) != int(signature[0])
                or int(meta["sig_sum_size"]) != int(signature[1])
                or int(meta["sig_min_mtime"]) != int(signature[2])
                or int(meta["sig_max_mtime"]) != int(signature[3])
            ):
                # Библиотека изменилась после поиска. Строго — кэш невалиден;
                # но тогда любой фоновый скан стирал бы результаты. Поэтому
                # при allow_stale отдаём сохранённое, а UI предупреждает.
                if not allow_stale:
                    return None
            exact: dict[int, list[str]] = {}
            similar: dict[int, list[str]] = {}
            scores: dict[int, float] = {}
            cached_features = bool(meta["features_on"])
            for r in conn.execute(
                "SELECT kind,group_id,path,similarity FROM sim.duplicate_cache_groups "
                "WHERE scope=? AND threshold=? AND features_on=? "
                "AND kind IN ('exact','similar') ORDER BY kind,group_id,rowid",
                (scope_key, saved_threshold, 1 if cached_features else 0),
            ):
                bucket = exact if r["kind"] == "exact" else similar
                gid = int(r["group_id"])
                bucket.setdefault(gid, []).append(r["path"])
                if r["kind"] == "similar" and r["similarity"] is not None:
                    scores[gid] = float(r["similarity"])
            exact_groups = [exact[k] for k in sorted(exact)]
            similar_groups = [similar[k] for k in sorted(similar)]
            if not exact_groups and not similar_groups:
                return None
            similar_scores = [scores.get(k) for k in sorted(similar)]
            return exact_groups, similar_groups, cached_features, similar_scores
        finally:
            conn.close()

    def save_partial_duplicate_cache(
        self,
        scope: str | None,
        threshold: int,
        features_on: bool,
        exact_groups: list[list[str]],
        similar_groups: list[list[str]],
        pending_groups: list[list[str]] | None = None,
    ):
        """Добавить найденные группы в кэш без удаления существующих записей.

        Используется для инкрементального сохранения промежуточных результатов
        поиска: чекпойнты каждые несколько секунд и финальный сброс при
        отмене. Если пользователь нажмёт «Отмена», закроет приложение или
        процесс упадёт, уже найденные пары останутся в БД.

        ``pending_groups`` — пары, ещё не прошедшие геометрическую
        верификацию (этап В). Все частичные строки хранятся с видами
        ``partial_*``: показываются только при восстановлении аварийно
        прерванного поиска и не попадают в итоговый кэш при обычной отмене.
        """
        scope_key = _norm(scope) if scope else ""
        conn = self._conn()
        try:
            # Определяем следующий свободный group_id, чтобы не конфликтовать
            # с существующими записями того же scope/threshold.
            max_gid = conn.execute(
                "SELECT COALESCE(MAX(group_id), -1) FROM sim.duplicate_cache_groups "
                "WHERE scope=? AND threshold=? AND features_on=?",
                (scope_key, int(threshold), 1 if features_on else 0),
            ).fetchone()[0]
            next_gid = int(max_gid) + 1

            rows = []
            kind_groups = (
                ("partial_exact", exact_groups),
                ("partial_similar", similar_groups),
                ("partial_pending", pending_groups or []),
            )
            for kind, groups in kind_groups:
                for group in groups:
                    gid = next_gid
                    next_gid += 1
                    for p in group:
                        rows.append(
                            (scope_key, int(threshold), 1 if features_on else 0, kind, gid, _norm(p))
                        )
            if rows:
                conn.executemany(
                    "INSERT INTO sim.duplicate_cache_groups(scope,threshold,features_on,kind,group_id,path) "
                    "VALUES(?,?,?,?,?,?)",
                    rows,
                )
            conn.commit()
        finally:
            conn.close()

    def load_partial_duplicate_cache(
        self,
        scope: str | None,
        include_pending: bool = False,
    ) -> tuple[list[list[str]], list[list[str]]] | None:
        """Загрузить частично сохранённые группы дублей для области scope.

        Возвращает (exact_groups, similar_groups) или None, если ничего нет.
        Используется для восстановления прогресса после отмены поиска.

        ``include_pending`` — включить пары, не прошедшие верификацию
        (``partial_pending``). Их показывает только восстановление после
        аварийного завершения; при обычной отмене они не должны попадать
        в итоговый кэш, поэтому по умолчанию выключены.
        """
        scope_key = _norm(scope) if scope else ""
        conn = self._conn()
        try:
            kinds = PARTIAL_KINDS if include_pending else ("partial_exact", "partial_similar")
            marks = ",".join("?" * len(kinds))
            rows = conn.execute(
                "SELECT kind,group_id,path FROM sim.duplicate_cache_groups "
                f"WHERE scope=? AND kind IN ({marks}) ORDER BY kind,group_id,rowid",
                (scope_key, *kinds),
            ).fetchall()
            if not rows:
                return None
            exact: dict[int, list[str]] = {}
            similar: dict[int, list[str]] = {}
            for r in rows:
                bucket = exact if r["kind"] == "partial_exact" else similar
                bucket.setdefault(int(r["group_id"]), []).append(r["path"])
            exact_groups = [exact[k] for k in sorted(exact)]
            similar_groups = [similar[k] for k in sorted(similar)]
            if not exact_groups and not similar_groups:
                return None
            return exact_groups, similar_groups
        finally:
            conn.close()

    def count_partial_duplicate_cache(self, scope: str | None) -> int:
        conn = self._conn()
        try:
            return int(conn.execute(
                "SELECT COUNT(*) AS n FROM sim.duplicate_cache_groups "
                "WHERE scope=? AND kind IN (?,?,?)",
                (_norm(scope) if scope else "", *PARTIAL_KINDS),
            ).fetchone()["n"])
        finally:
            conn.close()

    def drop_partial_duplicate_cache(self, scope: str | None):
        """Удалить частично сохранённые группы области.

        Вызывается в начале нового поиска: хвосты прерванных аварийных
        запусков не должны смешиваться с новыми результатами. Удаляются
        только строки ``partial_*`` — полный кэш (в том числе старый
        ``features_on=0``) не затрагивается.
        """
        scope_key = _norm(scope) if scope else ""
        conn = self._conn()
        try:
            conn.execute(
                "DELETE FROM sim.duplicate_cache_groups "
                "WHERE scope=? AND kind IN (?,?,?)",
                (scope_key, *PARTIAL_KINDS),
            )
            conn.commit()
        finally:
            conn.close()

    def clear_duplicate_cache(self, cancel=None) -> bool:
        """Полностью очистить кэш дубликатов (кнопка в настройках/меню).

        ``cancel`` — вызываемый объект: True = прервать. Само удаление SQLite
        выполняет мгновенно (truncate-оптимизация), поэтому отмена имеет смысл
        только до его начала.
        """
        return self.drop_duplicate_cache(None, cancel=cancel)

    def drop_duplicate_cache(self, scope: str | None = None, cancel=None) -> bool:
        if cancel is not None and cancel():
            return False
        conn = self._conn()
        try:
            if scope is None:
                conn.execute("DELETE FROM sim.duplicate_cache_groups")
                conn.execute("DELETE FROM sim.duplicate_cache_meta")
            else:
                key = _norm(scope) if scope else ""
                conn.execute("DELETE FROM sim.duplicate_cache_groups WHERE scope=?", (key,))
                conn.execute("DELETE FROM sim.duplicate_cache_meta WHERE scope=?", (key,))
            conn.commit()
            return True
        finally:
            conn.close()

