"""Персистентность поиска дубликатов: чекпойнты и частичный кэш.

Вынесено из ``DuplicateSearchController``: сохранение промежуточных пар
(чекпойнты), финальных групп и ограничение числа пар, уходящих в верификацию.
Весь стейт (``_last_scope``, ``_persisted_pairs``, ``_checkpoint_interval`` и
прочее) живёт в контроллере; миксин только добавляет методы.

Ошибки записи кэша намеренно глушатся в лог: сбой БД не должен ронять поиск.
"""

from __future__ import annotations

import logging
import time

from app.mixins_base import MixinBase

logger = logging.getLogger(__name__)


class DuplicateSearchPersistenceMixin(MixinBase):
    def _partial_save(
        self,
        exact_groups: list[list[str]],
        similar_groups: list[list[str]],
        final: bool = False,
    ):
        """Сохранить готовые группы в БД без удаления старых записей.

        Вызывается в конце поиска: если приложение закроется раньше, чем
        страница запишет полный кэш, найденные группы останутся в БД.
        Промежуточные (ещё не сгруппированные) пары пишутся чекпойнтами
        ``_checkpoint`` — поэтому вызов с ``final=False`` ничего не делает.
        """
        if not final:
            return
        # Готовые кластеры важнее чекпойнтов: если приложение закроется до
        # полного сохранения кэша, восстановление покажет их, а не пары.
        try:
            self.catalog.drop_partial_duplicate_cache(getattr(self, "_last_scope", None))
        except Exception:
            logger.debug("partial duplicate cache cleanup failed", exc_info=True)
        try:
            self.catalog.save_partial_duplicate_cache(
                getattr(self, "_last_scope", None),
                int(getattr(self, "_last_threshold", 0)),
                False,
                exact_groups,
                similar_groups,
            )
        except Exception:
            logger.debug("partial save failed", exc_info=True)

    def _save_partial_pairs(self, pairs, pending: bool = False) -> None:
        """Дописать новые пары в частичный кэш (``features_on=0``).

        Каждая пара — группа из двух файлов: при восстановлении после сбоя
        группы собираются из пар как из рёбер. Уже сохранённые пары повторно
        не пишем, иначе чекпойнты каждые несколько секунд раздували бы БД.

        ``pending`` — пары ещё не прошли этап В: при обычной отмене они не
        должны попасть в итоговый кэш, но при аварийном завершении их
        показывают как найденное.
        """
        fresh: list[list[str]] = []
        for a, b, *_rest in pairs:
            key = (a, b) if a < b else (b, a)
            if key in self._persisted_pairs:
                continue
            fresh.append([a, b])
        if not fresh:
            return
        try:
            self.catalog.save_partial_duplicate_cache(
                getattr(self, "_last_scope", None),
                int(getattr(self, "_last_threshold", 0)),
                False,
                [],
                [] if pending else fresh,
                fresh if pending else None,
            )
        except Exception:
            logger.debug("partial duplicate save failed", exc_info=True)
            return
        for a, b in fresh:
            self._persisted_pairs.add((a, b) if a < b else (b, a))

    def _replace_partial_pairs(self, pairs) -> None:
        """Переписать частичный кэш области парами (при отмене поиска).

        Чекпойнты могли успеть сохранить часть пар как pending (до этапа В).
        При отмене результат — всё, что найдено к этому моменту, поэтому
        частичные строки заменяются целиком и уже как подтверждённые.
        """
        scope = getattr(self, "_last_scope", None)
        try:
            self.catalog.drop_partial_duplicate_cache(scope)
        except Exception:
            logger.debug("partial duplicate cache cleanup failed", exc_info=True)
            return
        self._persisted_pairs.clear()
        self._last_checkpoint = 0.0
        self._save_partial_pairs(pairs)

    def _limit_verified(self, verified: list[tuple[str, str, float]]) -> list[tuple[str, str, float]]:
        """Ограничить число пар, уходящих в ORB и partial-кэш.

        Без этого на большой библиотеке семантика пропускала 13 млн пар:
        база разрасталась до десятков ГБ, а этап В стал бы невыполнимым.
        Оставляем самые сильные пары и честно пишем в лог/UI, что результат
        ограничен настройкой.
        """
        from app.config import settings
        from app.duplicates_util import DEFAULT_MAX_VERIFY_PAIRS

        try:
            limit = int(str(settings().value("duplicates/max_verify_pairs", DEFAULT_MAX_VERIFY_PAIRS)))
        except ValueError:
            limit = DEFAULT_MAX_VERIFY_PAIRS
        if limit <= 0 or len(verified) <= limit:
            return verified
        before = len(verified)
        verified = sorted(verified, key=lambda item: item[2], reverse=True)[:limit]
        allowed = {(a, b) for a, b, _ in verified}
        self.pair_pct = {
            key: value for key, value in self.pair_pct.items()
            if key in allowed or (key[1], key[0]) in allowed
        }
        if not getattr(self, "_limit_warned", False):
            self._limit_warned = True
            logger.warning(
                "Этап Б: пар %d → %d (лимит duplicates/max_verify_pairs) — результат частичный",
                before, len(verified),
            )
            self._emit_phase("Этап Б: результат ограничен лимитом пар (см. настройки)")
        return verified

    def _checkpoint(self, pairs, pending: bool = False) -> None:
        """Периодически (не чаще ``checkpoint_interval``) сохранять пары.

        Вызывается из циклов этапов Б, Б-2 и В: без этого аварийное
        завершение приложения теряло всё найденное за часы работы.
        """
        now = time.monotonic()
        if now - self._last_checkpoint < self._checkpoint_interval:
            return
        self._last_checkpoint = now
        # Чекпойнты не должны расти бесконечно: при долгом этапе Б они
        # накапливали >1 млн строк. Держим не более 2 лимитов.
        from app.config import settings
        from app.duplicates_util import DEFAULT_MAX_VERIFY_PAIRS

        limit = int(str(settings().value("duplicates/max_verify_pairs", DEFAULT_MAX_VERIFY_PAIRS)))
        if limit > 0:
            scope = getattr(self, "_last_scope", None)
            try:
                if self.catalog.count_partial_duplicate_cache(scope) > limit * 2:
                    self.catalog.drop_partial_duplicate_cache(scope)
                    self._persisted_pairs.clear()
            except Exception:
                logger.debug("partial cache trim failed", exc_info=True)
        self._save_partial_pairs(pairs, pending=pending)
