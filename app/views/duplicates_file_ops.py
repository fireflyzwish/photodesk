"""Файловые операции на странице дубликатов.

Удаление в Корзину, перемещение выбранных фото, дроп карточек на ленту и
перегруппировка похожих. Все методы работают с состоянием ``DuplicatesPage``
через mixin; чистая логика фильтрации групп оставлена как staticmethod.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QMessageBox

from app.duplicates_util import plural_files as _plural_files
from app.i18n import t
from app.mixins_base import MixinBase

logger = logging.getLogger(__name__)


class DuplicatesFileOpsMixin(MixinBase):
    def _delete_paths_from_viewer(self, paths: list[str]):
        """Удалить фото из сравнения и остаться в просмотрщике.

        После удаления показываем эталон и следующий дубликат из той же
        группы, а не перескакиваем в следующую группу.
        """
        if self.searching:
            return
        # запоминаем состав группы и её строку ДО удаления: после перестройки
        # дерева текущим может стать уже другой узел
        group_paths = self._group_photo_paths() or list(self._viewer._paths)
        old_reference = self._viewer._reference
        _tree = self._active_groups_tree()
        _item = _tree.currentItem()
        old_row = _tree.indexFromItem(_item).row() if _item is not None else -1
        deleted = set(paths or [])
        allowed = self._current_group_paths()
        self._checked = deleted & allowed
        if not self._checked:
            return
        self._delete_checked(confirm=False)
        if self._stack.currentIndex() != 1:
            return  # удаление не состоялось — вьюер и так закрыт

        remaining = [p for p in group_paths if os.path.isfile(p)]
        if len(remaining) < 2:
            # группа исчерпана: вместо закрытия просмотра переходим на
            # следующую пару (она оказалась на месте удалённой строки)
            if self._open_group_row(old_row) or self._open_group_row(max(0, old_row - 1)):
                return
            self._close_viewer()
            return
        similar = self._tabs.currentIndex() == 1
        reference = old_reference if old_reference in remaining else self._reference_of(remaining, similar)
        # следующий по порядку дубликат после удалённого (по кругу)
        next_dup = None
        removed_path = next(iter(deleted), None)
        if removed_path in group_paths:
            i = group_paths.index(removed_path)
            for cand in group_paths[i + 1:] + group_paths[:i]:
                if cand in remaining and cand != reference:
                    next_dup = cand
                    break
        if next_dup is None:
            next_dup = next((p for p in remaining if p != reference), None)
        idx = remaining.index(next_dup) if next_dup else (1 if remaining[0] == reference else 0)
        similarity = self._pair_pct(reference, remaining[idx])
        self._viewer.show_photos(remaining, idx, reference, similarity)
        self._update_pair_navigation()

    def _delete_checked(self, paths: list[str] | None = None, confirm: bool = True):
        # страховка: удаляем только фото из выбранной группы
        # Точные копии могут одновременно присутствовать и в «Похожих».
        # Удалённые в предыдущем проходе пути больше не трогаем, даже если
        # они остались в другой вкладке кэша.
        gone_already = set(self.deleted_paths)
        if paths is None:
            paths = sorted(self._checked & self._current_group_paths())
        else:
            paths = sorted(set(paths) & self._current_group_paths())
        paths = [p for p in paths if p not in gone_already and os.path.isfile(p)]
        if not paths:
            return
        if confirm:
            answer = QMessageBox.question(
                self, t('ui_25185c0ec724', "Удаление дубликатов"),
                f"Отправить в Корзину {len(paths)} {_plural_files(len(paths))} "
                f"из выбранной группы?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        # Через модуль страницы: скриптовые тесты патчат
        # app.views.duplicates.move_to_recycle_bin, а не новый миксин.
        from app.views import duplicates as _dup_page

        succeeded, failed = _dup_page.move_to_recycle_bin(paths)
        if succeeded:
            try:
                for thumb in self.catalog.remove_photos(succeeded):
                    if thumb and os.path.exists(thumb):
                        try:
                            os.remove(thumb)
                        except OSError:
                            pass
                self.catalog.drop_hash_cache(succeeded)
            except Exception:
                # Файлы уже в корзине, но запись в БД не удалась.
                # Следующий скан очистит «призрачные» строки.
                logger.debug("remove_photos/drop_hash_cache failed for %d files", len(succeeded), exc_info=True)
            self.deleted_paths.extend(succeeded)
            gone = set(succeeded)
            for p in gone:
                self._info.pop(p, None)
            self._checked -= gone
            for attr in ("exact_groups", "similar_groups", "_all_similar"):
                setattr(self, attr, self._filter_groups(getattr(self, attr), gone))
            # Полная перекластеризация и перестройка дерева из 70 тыс. групп
            # занимали минуту в UI-потоке. Удаляем только затронутые узлы.
            for tree in (self._groups_exact, self._groups_similar):
                self._prune_tree(tree, gone)
            self._update_views()
            self._rebuild_feed()
            self._update_delete_btn()
            if self._searched_once:
                # запись 196 тыс. строк кэша уносим в фон, чтобы удаление
                # одного файла не блокировало интерфейс
                self._save_cache_async()
        if failed:
            QMessageBox.warning(self, t('ui_25185c0ec724', "Удаление дубликатов"), f"Не удалось удалить: {len(failed)}")
        self.photosDeleted.emit(list(succeeded or []))

    def _move_selected_to_folder(self):
        paths = sorted(self._checked & self._current_group_paths())
        if not paths:
            # если ничего не отмечено — пробуем текущий выбранный путь
            if self._selected_path:
                paths = [self._selected_path]
        if not paths:
            return
        target = QFileDialog.getExistingDirectory(self, "Выберите папку назначения")
        if not target:
            return
        moves = []
        failed = 0
        for src in paths:
            src_p = Path(src)
            if not src_p.exists() or not src_p.is_file():
                continue
            if os.path.normpath(str(src_p.parent)) == os.path.normpath(target):
                continue
            dest = Path(target) / src_p.name
            if dest.exists():
                stem, suffix = src_p.stem, src_p.suffix
                n = 2
                while dest.exists():
                    dest = Path(target) / f"{stem} ({n}){suffix}"
                    n += 1
            try:
                shutil.move(str(src_p), str(dest))
                moves.append((str(src_p), str(dest)))
            except OSError:
                failed += 1
        if failed:
            QMessageBox.warning(self, t('ui_3c79fb960320', "Перемещение"), f"Не удалось переместить: {failed}")
        if not moves:
            return
        try:
            for _old, thumb in self.catalog.move_photos(moves):
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
        except Exception:
            logger.warning("move_photos failed for %d moves — rollback files", len(moves), exc_info=True)
            restored = 0
            for src, dest in reversed(moves):
                try:
                    if os.path.exists(dest) and not os.path.exists(src):
                        shutil.move(dest, src)
                        restored += 1
                except OSError:
                    logger.warning("could not roll back %s -> %s", dest, src, exc_info=True)
            QMessageBox.warning(
                self, t('ui_3c79fb960320', "Перемещение"),
                f"Не удалось обновить каталог. Файлы возвращены: {restored} из {len(moves)}. "
                "Повторите операцию.",
            )
            return
        # Перенесённые фото остаются в своих группах дубликатов под новыми
        # путями (как при дропе на ленту), а не выпадают из них; выделение
        # тоже переезжает на новые пути внутри _rewrite_group_paths.
        self._rewrite_group_paths(dict(moves))
        if self._searched_once:
            # подпись области могла измениться (перенос между папками) —
            # сохраняем обновлённые пути групп в кэше
            self._save_signature = None
            self._save_cache()
        self._rebuild_groups()
        self.photosMoved.emit([d for _, d in moves])

    @staticmethod
    def _filter_groups(groups: list[list[str]], gone: set[str]) -> list[list[str]]:
        out = []
        for g in groups:
            rest = [p for p in g if p not in gone]
            if len(rest) >= 2:
                out.append(rest)
        return out

    # ------------------------------------------------- дроп карточек на ленту
    def _on_feed_drop(self, paths: list[str], target_folder: str):
        """Дроп карточек на ленту: переместить файлы в папку секции.

        Физический перенос на диске + обновление каталога + переписывание
        путей во всех структурах страницы, после чего лента перерисовывается
        и карточка «переезжает» в другую секцию-папку.
        """
        target = os.path.normpath(target_folder)
        # тянем только файлы каталога (drag из ленты); внешние дропы игнорируем
        wanted = [p for p in paths if p in self._info]
        if not wanted:
            return
        moves: list[tuple[str, str]] = []
        failed = 0
        for src in wanted:
            src_p = Path(src)
            if not src_p.exists() or not src_p.is_file():
                continue
            if os.path.normpath(str(src_p.parent)) == target:
                continue  # файл уже в этой папке/секции
            dest = Path(target) / src_p.name
            if dest.exists():
                stem, suffix = src_p.stem, src_p.suffix
                n = 2
                while dest.exists():
                    dest = Path(target) / f"{stem} ({n}){suffix}"
                    n += 1
            try:
                shutil.move(str(src_p), str(dest))
                moves.append((str(src_p), str(dest)))
            except OSError:
                failed += 1
        if failed:
            QMessageBox.warning(self, t('ui_3c79fb960320', "Перемещение"), f"Не удалось переместить: {failed}")
        if not moves:
            return
        try:
            for _old, thumb in self.catalog.move_photos(moves):
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
        except Exception:
            logger.warning("move_photos failed for %d moves — rollback files", len(moves), exc_info=True)
            restored = 0
            for src, dest in reversed(moves):
                try:
                    if os.path.exists(dest) and not os.path.exists(src):
                        shutil.move(dest, src)
                        restored += 1
                except OSError:
                    logger.warning("could not roll back %s -> %s", dest, src, exc_info=True)
            QMessageBox.warning(
                self, t('ui_3c79fb960320', "Перемещение"),
                f"Не удалось обновить каталог. Файлы возвращены: {restored} из {len(moves)}. "
                "Повторите операцию.",
            )
            return
        self._rewrite_group_paths(dict(moves))
        if self._searched_once:
            # подпись области изменилась (файлы переехали) — кэш пересчитаем
            self._save_signature = None
            self._save_cache()
        self._rebuild_groups()
        self.photosMoved.emit([d for _, d in moves])

    def _rewrite_group_paths(self, mapping: dict[str, str]) -> None:
        """После перемещения файлов обновить пути во всех структурах страницы.

        ``mapping`` — {старый_путь: новый_путь}. Дубликаты остаются дубликатами:
        карточка не исчезает из групп, а меняет папку внутри секций ленты.
        """
        if not mapping:
            return

        def rw(groups: list[list[str]]) -> list[list[str]]:
            return [[mapping.get(p, p) for p in g] for g in groups]

        self.exact_groups = rw(self.exact_groups)
        self._all_similar = rw(self._all_similar)
        self.similar_groups = rw(self.similar_groups)
        if self._cache_scores:
            # Ключи обычно пары путей (a, b), но в старых/тестовых данных
            # встречаются и одиночные пути: переписываем оба конца пары,
            # одиночный ключ — как раньше.
            def _rw_key(k):
                if isinstance(k, tuple) and len(k) == 2:
                    return (mapping.get(k[0], k[0]), mapping.get(k[1], k[1]))
                return mapping.get(k, k)

            self._cache_scores = {
                _rw_key(k): v for k, v in self._cache_scores.items()
            }
        self._checked = {mapping.get(p, p) for p in self._checked}
        for old in mapping:
            self._info.pop(old, None)
        # метаданные по новым путям (folder — новая секция ленты)
        self._ensure_info([list(mapping.values())])

    # ------------------------------------------------------- перегруппировка
    def _on_regroup(self, paths: list[str], target_paths: list[str]):
        """Дроп карточки на группу в дереве «Похожие»: перенести файлы туда.

        Работает по мастер-списку ``_all_similar``: из прочих групп файлы
        убираются (группы из <2 файлов растворяются), в целевую добавляются.
        """
        moved = [p for p in paths if p in self._info]
        if not moved or not target_paths:
            return
        moved_set = set(moved)
        tset = frozenset(target_paths)
        groups = [list(g) for g in self._all_similar]
        target_idx = next(
            (i for i, g in enumerate(groups) if frozenset(g) == tset), None
        )
        if target_idx is None:
            # целевой группы нет в мастер-списке (перегруппировка не определена)
            return
        changed = False
        for i, g in enumerate(groups):
            if i == target_idx:
                continue
            rest = [p for p in g if p not in moved_set]
            if len(rest) != len(g):
                changed = True
                groups[i] = rest if len(rest) >= 2 else []
        if moved_set & set(groups[target_idx]):
            pass  # уже в этой группе — добавление не изменит состав
        else:
            changed = True
            groups[target_idx] = list(dict.fromkeys(list(groups[target_idx]) + moved))
        if not changed:
            return
        self._all_similar = [g for g in groups if len(g) >= 2]
        # проценты перемещённых файлов больше не относятся к новой группе
        # (пара «эталон—файл» для неё не считалась) — сбрасываем пары с ними,
        # а также одиночные ключи старого формата.
        for key in [k for k in self._cache_scores if moved_set & set(k if isinstance(k, tuple) else (k,))]:
            self._cache_scores.pop(key, None)
        self._recluster()
        if self._searched_once:
            self._save_cache()
