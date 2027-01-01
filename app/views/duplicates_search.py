"""Search orchestration helpers for the duplicates page."""

from __future__ import annotations

from app.config import as_int, settings
from app.duplicate_search import (
    SIMILAR_PHASH_TOLERANCE,
    SearchConfig,
    semantic_threshold_from_similarity,
)
from app.hashing import SIMILAR_MAX_THRESHOLD, similarity_pct
from app.i18n import t
from app.views.duplicates_cache import _BackgroundThread


class DuplicatesSearchMixin:
        def _begin_work(self, text: str):
            """Общий вход в фоновую работу страницы: флаги, блокировка кнопок, подсказка."""
            self.searching = True
            self.searchingChanged.emit(True)
            self._was_cancelled = False
            self._set_controls_enabled(False)
            # Прогресс, фаза и управление живут в «Очереди задач» главного окна.
            # В рабочей области — только одно сообщение без шкалы и без счётчиков.
            self._grid.setVisible(False)
            self._members_empty.setText(text)
            self._members_empty.setVisible(True)
            self._group_lbl.setText(t('ui_579666be632b', "Файлы выбранной группы"))
            self._group_lbl.setToolTip("")

        def _start_worker(self, target, *args, text: str | None = None):
            if text is None:
                text = t("preparing", "Подготовка…")
            self._begin_work(text)
            self._thread = _BackgroundThread(target, args)
            self._thread.start()

        def _start_search(self, rebuild: bool = False, force: bool = False):
            if self.searching:
                return
            # Кэш показываем только при автоматическом входе/смене параметров.
            # Явный клик «Найти» (force=True) обязан запустить поиск заново —
            # иначе повторное нажатие выглядело как неработающая кнопка.
            if not rebuild and not force and self._load_cached_results(allow_partial=False):
                return
            self._start_new_search(rebuild=rebuild)

        def start_rebuild(self):
            """Публичный метод для перехеширования (вызывается из тестов и внешнего кода)."""
            self._start_search(rebuild=True)

        def _start_new_search(self, rebuild: bool = False):
            """Запуск нового 3-этапного поиска (DuplicateSearchController)."""
            if self._new_ctrl is not None and self._new_ctrl.searching:
                return
            self._searched_once = True
            self._info = {}
            self.exact_groups = []
            self.similar_groups = []
            self._all_similar = []
            # Оценки прошлого кэша больше не соответствуют новому поиску
            self._cache_scores = {}
            self._stack.setCurrentIndex(0)
            for i in range(self._header_layout.count()):
                item = self._header_layout.itemAt(i)
                if item.widget():
                    item.widget().show()
            self._header_layout.setContentsMargins(0, 0, 0, 0)
            self._checked.clear()

            # radio-кнопки области не в QButtonGroup, поэтому читаем состояние
            # напрямую: если выбрана «Папка» — ищем в ней, иначе — всю библиотеку
            scope = self.current_folder if self._rb_current.isChecked() else None

            # Порог поиска задаётся в настройках и не зависит от ползунка:
            # ползунок в главном окне лишь фильтрует уже найденные группы по их
            # реальной оценке. Так «83 %» означает именно 83+ %, а не «ищем всё,
            # а потом показываем то, что прошло по другой шкале».
            search_pct = as_int(settings().value("duplicates/search_threshold_pct", 70), 70)
            settings_bits = max(0, min(SIMILAR_MAX_THRESHOLD, round(64 * (1 - search_pct / 100.0))))
            # Если пользователь сдвинул ползунок влево (мягче настроенного
            # порога), поиск обязан искать до этого более мягкого порога;
            # более строгий ползунок просто отфильтрует уже найденное.
            search_bits = max(settings_bits, int(self._threshold))
            self._search_threshold = search_bits
            semantic_threshold = semantic_threshold_from_similarity(similarity_pct(search_bits))
            from app import onnx_embeddings as ml

            raw_space = str(settings().value("duplicates/embedding_space", "dinov2_small"))
            embedding_space = (
                "semantic" if raw_space == "semantic" else ml.normalize_space(raw_space)
            )
            config = SearchConfig(
                scope=scope,
                use_faces=True,
                use_objects=True,
                phash_tolerance=SIMILAR_PHASH_TOLERANCE,
                semantic_threshold=semantic_threshold,
                rebuild=rebuild,
                embedding_space=embedding_space,
            )

            self._begin_work(
                t("duplicates_search_running", "Выполняется поиск дубликатов…\nПрогресс и управление задачей — в «Очереди задач».")
            )
            # очистить прошлые группы: во время поиска не должно быть старых строк
            self._rebuild_groups()
            if rebuild:
                self.catalog.clear_semantic(scope)
            self._new_ctrl.start(config)

        def _stop_new_search(self):
            if self._new_ctrl is not None:
                self._new_ctrl.stop()

        def _on_new_finished(self, cancelled: bool):
            self.searching = False
            failed = (
                getattr(self._new_ctrl, "last_error", None)
                if self._new_ctrl is not None
                else None
            )
            self._was_cancelled = bool(cancelled and not failed)
            self.searchingChanged.emit(False)
            self._set_controls_enabled(True)
            if failed:
                # Сбой — не отмена: частичные пары из чекпойнтов нельзя
                # выдавать за готовые группы (иначе все группы по 2 файла).
                self.exact_groups = []
                self.similar_groups = []
                self._all_similar = []
                self._cache_scores = {}
                self._rebuild_groups()
                self._hash_note_lbl.setText(
                    t("duplicate_search_failed", "Ошибка поиска — см. photodesk.log")
                )
                self._hash_note_lbl.setVisible(True)
                self._update_delete_btn()
                return
            if self._new_ctrl is not None:
                self.exact_groups = self._new_ctrl.exact_groups
                # Полный список — в мастер-хранилище, similar_groups собирает
                # _recluster с учётом порога ползунка.
                self._all_similar = self._new_ctrl.similar_groups
                # При отмене пытаемся восстановить частично сохранённые результаты из БД,
                # чтобы не потерять уже вычисленные группы.
                if cancelled:
                    partial = self.catalog.load_partial_duplicate_cache(self._scope())
                    if partial is not None:
                        partial_exact, partial_similar = partial
                        # Чекпойнты пишут подтверждённые пары; собираем из них
                        # связные группы, а не показываем все пары двойками.
                        partial_similar = self._cluster_partial_groups(partial_similar)
                        # Объединяем с уже полученными (частичное сохранение могло
                        # дублировать последние группы — берём объединение).
                        self.exact_groups = self._merge_groups(self.exact_groups, partial_exact)
                        self._all_similar = self._merge_groups(self._all_similar, partial_similar)
                # Заполняем _info для совместимости с остальным UI (лента, отметки)
                all_paths = {p for g in (self.exact_groups + self._all_similar) for p in g}
                if all_paths:
                    self._info = self.catalog.photo_infos(sorted(all_paths))
            # Отменённый поиск не должен стирать с экрана прежний результат:
            # если новый поиск ничего не успел найти, возвращаем сохранённый кэш.
            if cancelled and not (self.exact_groups or self._all_similar):
                if self._load_cached_results():
                    self._was_cancelled = True
                    self._hash_note_lbl.setText(
                        t('ui_e27d5f972b1f', "Поиск прерван — показан результат из сохранённого кэша")
                    )
                    self._hash_note_lbl.setVisible(True)
                    self._update_delete_btn()
                    return
            # Персистентность: сохраняем результаты поиска в БД (они же — то,
            # что показывает вкладка «Похожие»: _recluster уже отфильтровал
            # группы по ползунку). При отмене пустой результат НЕ пишем —
            # save_duplicate_cache сначала удаляет все группы области, и пустая
            # запись стёрла бы сохранённый ранее результат безвозвратно.
            self._recluster()
            if not cancelled or self.exact_groups or self.similar_groups:
                self._save_cache(force=not cancelled)
            self._update_delete_btn()
            note = t("search_cancelled", "Поиск прерван") if cancelled else t("done_short", "Готово")
            ctrl = self._new_ctrl
            if ctrl is not None and getattr(ctrl, "_lazy_semantic", False):
                # Пользователь должен понимать, почему «похожие» стали строже
                # на большой библиотеке, и знать, как получить мягкий порог.
                note += t(
                    "lazy_semantic_note",
                    " · Большая библиотека: порог «похожих» автоматически ужесточён до 0.95 (иначе пар было бы миллиарды). Для мягкого порога выберите конкретную папку.",
                )
            self._hash_note_lbl.setText(note)
            self._hash_note_lbl.setVisible(True)

        @staticmethod
        def _merge_groups(
            current: list[list[str]], partial: list[list[str]]
        ) -> list[list[str]]:
            """Объединить текущие группы с частично сохранёнными, исключая дубли."""
            seen: set[frozenset[str]] = {frozenset(g) for g in current}
            merged = [list(g) for g in current]
            for g in partial:
                fs = frozenset(g)
                if fs not in seen:
                    merged.append(list(g))
                    seen.add(fs)
            return merged


        def _cluster_partial_groups(self, groups: list[list[str]]) -> list[list[str]]:
            """Частичный кэш хранит подтверждённые пары — собрать связные группы."""
            from app.duplicates_util import cluster_verified_pairs

            pairs = [g for g in groups if len(g) == 2]
            large = [list(g) for g in groups if len(g) != 2]
            if not pairs:
                return large
            ctrl = self._new_ctrl
            edges = []
            for a, b in pairs:
                score = 0.0
                if ctrl is not None:
                    score = (
                        ctrl.pair_pct.get((a, b))
                        or ctrl.pair_pct.get((b, a))
                        or 0.0
                    )
                edges.append((a, b, float(score), {}))
            return large + cluster_verified_pairs(edges)

        def _on_phase(self, _text: str):
            """Прогресс и фаза живут в «Очереди задач» — локально не дублируем."""
            # Подсказка в рабочей области уже показывает общее сообщение о поиске.

        def _on_progress(self, _done: int, _total: int, _name: str):
            """Прогресс живёт в «Очереди задач» — локально не дублируем."""
            # Никаких локальных полос: единственный источник правды — очередь задач.

        def _set_controls_enabled(self, enabled: bool):
            for w in (
                self._rb_library, self._rb_current, self._thr_slider,
                self._ref_combo, self._btn_search,
                self._mark_btn, self._unmark_btn,
            ):
                w.setEnabled(enabled)
            self._update_delete_btn()
