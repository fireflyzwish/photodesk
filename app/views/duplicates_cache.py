"""Cache loading/saving helpers for the duplicates page.

Extracted from DuplicatesPage as a mixin: methods keep using ``self`` exactly
as before, so no signals, widget names or search logic change.
"""

from __future__ import annotations

import logging
import os

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QTreeWidget

from app.duplicates_util import plural_folders as _plural_folders
from app.i18n import t

logger = logging.getLogger(__name__)
_ROLE_PATH = int(Qt.ItemDataRole.UserRole)


class _BackgroundThread(QThread):
    def __init__(self, target, args=()):
        super().__init__()
        self._target = target
        self._args = args

    def run(self):
        self._target(*self._args)


class DuplicatesCacheMixin:
        def _load_cached_results(self, allow_partial: bool = True) -> bool:
            """Показать сохранённый результат для текущей области.

            Сначала ищем свежий кэш (подпись области совпадает). Если его нет,
            показываем сохранённый ранее даже при изменившейся библиотеке: иначе
            любой фоновый скан (добавил/удалил файл) «стирал» бы результаты, и
            после перезапуска пользователь видел «Нет сохранённых результатов».

            ``allow_partial`` — разрешить показ незавершённого поиска (чекпойнты
            прерванного аварийно запуска). Кнопка «Найти» передаёт False: она
            обязана довести поиск до конца, а не показать те же частичные группы.
            """
            scope = self._scope()
            signature = self.catalog.scope_signature(scope)
            loaded = None
            stale = False
            # features_on до загрузки неизвестен (он хранится в самом кэше); в новом
            # конвейере геометрическая верификация (ORB) выполняется всегда, поэтому
            # пробуем оба варианта — иначе кэш, сохранённый со старым значением,
            # никогда не загружался бы. Порог тоже пробуем и текущий, и любой
            # сохранённый: ползунок мог сдвинуться после поиска, а фильтрация
            # по порогу теперь делается при показе (_recluster).
            for allow_stale in (False, True):
                for feat in (True, False):
                    for thr in (self._threshold, None):
                        try:
                            loaded = self.catalog.load_duplicate_cache(
                                scope, thr, feat, signature,
                                allow_stale=allow_stale,
                                # fallback (thr=None): принимаем любой кэш, независимо
                                # от сохранённого порога. Кэш с БОЛЕЕ СТРОГИМ порогом
                                # (меньше бит = выше %) — это подмножество пар, все они
                                # проходят и новый мягкий порог. Кэш с БОЛЕЕ МЯГКИМ
                                # порогом — надмножество, отфильтруем в _recluster.
                                # В обоих случаях показ корректен.
                                min_threshold=0,
                            )
                        except Exception:
                            logger.debug("swallowed exception", exc_info=True)
                            loaded = None
                        if loaded is not None:
                            break
                    if loaded is not None:
                        break
                if loaded is not None:
                    stale = allow_stale
                    break
            if loaded is None:
                if allow_partial and self._load_partial_results(scope):
                    return True
                return False
            exact, similar, _cached_features, similar_scores = loaded
            # Раньше кэш без оценок similarity считался невалидным и отбрасывался.
            # Теперь dHash из GUI убран, поэтому «нет оценки» — это просто
            # неизвестный процент: показываем группы, а _recluster не режет их
            # по ползунку (см. проверку real <= 0).
            # Реальные похожести из кэша: используются для показа процентов и
            # фильтрации по ползунку после перезапуска (когда контроллера нет).
            self._cache_scores = {}
            # strict=False: у legacy-кэша длина списка оценок может не совпадать
            for g, score in zip(similar, similar_scores, strict=False):
                if score is None:
                    continue
                for p in g:
                    self._cache_scores[p] = float(score)
            paths = {p for g in (exact + similar) for p in g if isinstance(p, str)}
            self._info = self.catalog.photo_infos(list(paths))
            self.exact_groups = [g for g in ([p for p in g if p in self._info] for g in exact) if len(g) >= 2]
            self._all_similar = [g for g in ([p for p in g if p in self._info] for g in similar) if len(g) >= 2]
            self._searched_once = True
            self._was_cancelled = False
            self._too_many = False
            if stale:
                self._partial_note = (
                    "Библиотека изменилась после поиска — результаты могут быть неполными. "
                    "Нажмите «Найти», чтобы обновить."
                )
            else:
                self._partial_note = ""
            self._hash_note = ""
            self._recluster()
            # предупреждение показываем сразу: _load_cached_results вызывается и при
            # смене папки, где отдельного обновления подписи нет
            self._hash_note_lbl.setText(self._partial_note)
            self._hash_note_lbl.setVisible(bool(self._partial_note))
            return True

        def _load_partial_results(self, scope: str | None) -> bool:
            """Показать результаты незавершённого поиска (чекпойнты).

            Пока идёт поиск, найденные пары периодически пишутся в
            ``sim.duplicate_cache_groups`` с ``features_on=0`` и без подписи
            области — полный кэш их не видит, поэтому после аварийного закрытия
            приложения они доступны только здесь. Пары сшиваются в группы
            (файлы, связанные парами, попадают в одну), чтобы не показывать
            вместо кластеров сотни отдельных пар.
            """
            try:
                # pending — пары до этапа В: показываем их только при
                # восстановлении, в обычный кэш они не попадают
                partial = self.catalog.load_partial_duplicate_cache(
                    scope, include_pending=True
                )
            except Exception:
                logger.debug("partial duplicate cache load failed", exc_info=True)
                return False
            if not partial:
                return False
            exact_partial, similar = partial
            paths = {
                p for g in (exact_partial + similar) for p in g if isinstance(p, str)
            }
            if not paths:
                return False
            self._info = self.catalog.photo_infos(sorted(paths))
            # Чекпойнт хранит каждую пару отдельной группой — сшиваем их в
            # компоненты связности (как _cluster по подтверждённым рёбрам).
            parent: dict[str, str] = {}

            def find(x: str) -> str:
                parent.setdefault(x, x)
                root = x
                while parent[root] != root:
                    root = parent[root]
                while parent[x] != root:
                    parent[x], x = root, parent[x]
                return root

            for g in similar:
                alive = [p for p in g if p in self._info]
                if len(alive) < 2:
                    continue
                for p in alive[1:]:
                    ra, rb = find(alive[0]), find(p)
                    if ra != rb:
                        parent[rb] = ra
            comps: dict[str, list[str]] = {}
            for p in parent:
                comps.setdefault(find(p), []).append(p)
            groups = [sorted(c) for c in comps.values() if len(c) >= 2]
            exact_groups = [
                g for g in (
                    [p for p in g if p in self._info] for g in exact_partial
                ) if len(g) >= 2
            ]
            if not groups and not exact_groups:
                return False
            groups.sort(key=len, reverse=True)
            self.exact_groups = exact_groups
            self._all_similar = groups
            self._cache_scores = {}
            self._searched_once = True
            self._too_many = False
            self._hash_note = ""
            self._partial_note = (
                "Поиск был прерван: показаны уже найденные группы. "
                "Нажмите «Найти», чтобы завершить."
            )
            self._recluster()
            self._hash_note_lbl.setText(self._partial_note)
            self._hash_note_lbl.setVisible(True)
            return True

        def _prune_tree(self, tree: QTreeWidget, gone: set[str]):
            """Убрать удалённые пути из дерева, сохранив уцелевшие группы."""
            cur = tree.currentItem()
            old_row = tree.indexFromItem(cur).row() if cur is not None else -1
            removed = False
            for row in reversed(range(tree.topLevelItemCount())):
                item = tree.topLevelItem(row)
                if item is None:
                    continue
                paths = list(item.data(0, _ROLE_PATH) or ())
                kept = [p for p in paths if p not in gone]
                if len(kept) == len(paths):
                    continue
                if len(kept) < 2:
                    tree.takeTopLevelItem(row)
                    removed = True
                    continue
                # группа ещё жива: обновляем пути/счётчик, оставляя её выбранной
                item.setData(0, _ROLE_PATH, tuple(kept))
                item.setText(1, str(len(kept)))
                label = self._group_folder_label(kept, self._info)
                folders = {
                    self._info.get(p, {}).get("folder") or os.path.dirname(p) for p in kept
                }
                if len(folders) > 1:
                    label += f" · {len(folders)} {_plural_folders(len(folders))}"
                    from app.duplicates_presenter import _cross_folder_icon

                    item.setIcon(0, _cross_folder_icon())
                item.setText(0, label)
            if removed:
                count = tree.topLevelItemCount()
                if count:
                    tree.setCurrentItem(tree.topLevelItem(min(old_row, count - 1)) if old_row >= 0 else tree.topLevelItem(0))

        def _save_cache_async(self):
            """Переписать кэш дубликатов в фоне после удаления файлов."""
            scope = self._scope()
            signature = self.catalog.scope_signature(scope)
            self._save_signature = signature
            threshold = self._threshold
            exact = [list(g) for g in self.exact_groups]
            similar = [list(g) for g in self.similar_groups]
            scores = [self._real_group_pct(g) for g in self.similar_groups]

            def _write():
                self.catalog.save_duplicate_cache(
                    scope, threshold, True, signature, exact, similar, scores
                )

            thread = _BackgroundThread(_write)
            self._save_threads.append(thread)
            thread.finished.connect(
                lambda t=thread: self._save_threads.remove(t) if t in self._save_threads else None
            )
            thread.start()

        def _save_cache(self, force: bool = False):
            """Сохранить результаты поиска дубликатов в базу данных.

            ``force`` — сохранить даже пустой результат (завершённый поиск, который
            ничего не нашёл, должен очистить старый кэш). При отмене пустой
            результат не пишем, чтобы не затереть найденное ранее.
            """
            if not force and not self.exact_groups and not self.similar_groups:
                return
            try:
                # подпись области считается один раз на поиск: scope_signature —
                # это COUNT/SUM/MIN/MAX по сотням тысяч строк, а промежуточные
                # сохранения идут каждые несколько секунд
                signature = self._save_signature
                if signature is None:
                    signature = self.catalog.scope_signature(self._scope())
                self.catalog.save_duplicate_cache(
                    self._scope(),
                    self._threshold,
                    # ORB-верификация в новом конвейере выполняется всегда —
                    # бит features_on в метаданных кэша оставляем для схемы БД
                    True,
                    signature,
                    self.exact_groups,
                    self.similar_groups,
                    # реальные похожести групп — для показа процентов и
                    # фильтрации по ползунку после перезапуска
                    [self._real_group_pct(g) for g in self.similar_groups],
                )
            except Exception:
                # раньше ошибка глоталась на уровне debug — пользователь не узнавал,
                # что результаты не сохранились
                logger.warning(t('ui_60586a904179', "не удалось сохранить результаты дубликатов"), exc_info=True)
