"""Clustering/reference helpers for duplicate groups.

Extracted as a mixin from DuplicatesPage. All methods keep using ``self`` and
the page's state, so behaviour and call signatures stay unchanged.
"""

from __future__ import annotations

import os

from app.duplicates_util import group_folder_label
from app.hashing import similarity_pct
from app.paths import is_under as _is_within


class DuplicatesClusteringMixin:
        def _cluster(self) -> list[list[str]]:
            """Возвращает группы похожих: перекластеризация из старого снимка +
            рёбер (fallback для тестов), мастер-список последнего поиска,
            контроллер, либо показанный ранее список."""
            if self._snap is not None and self._edges is not None:
                return self._cluster_from_edges()
            if self._all_similar:
                return self._all_similar
            if self._new_ctrl is not None and self._new_ctrl.similar_groups:
                return self._new_ctrl.similar_groups
            return self.similar_groups

        def _cluster_from_edges(self) -> list[list[str]]:
            """Перекластеризация по старым ребрам с текущим порогом (_threshold)."""
            from app.hashindex import cluster_edges
            _max_d, ii, jj, dd = self._edges
            keep = dd <= self._threshold
            ii2, jj2, dd2 = ii[keep], jj[keep], dd[keep]
            alive = self._snap.alive
            live = alive[ii2] & alive[jj2]
            ii2, jj2, dd2 = ii2[live], jj2[live], dd2[live]
            if len(ii2) == 0:
                return []
            groups = cluster_edges(
                len(self._snap), (ii2, jj2, dd2), self._threshold, [], self._prefer_idx
            )
            return [
                [self._snap.paths[i] for i in g] for g in groups if len(g) >= 2
            ]

        def _prefer_idx(self, idxs: list[int]) -> int:
            """Выбор эталона по правилу пользователя (папка / дата)."""
            snap = getattr(self, "_snap", None)
            if snap is None or not idxs:
                return idxs[0] if idxs else -1
            paths = [snap.paths[i] for i in idxs]
            ref = self._rule_reference(paths)
            return idxs[paths.index(ref)]

        def _pair_pct(self, a: str, b: str) -> float | None:
            """Сходство пары: из попарной таблицы нового контроллера,
            либо из dHash-расстояния.

            Точные дубликаты (dHash расстояние 0) возвращают 100%.
            Для остальных пар используется семантическое сходство из контроллера,
            либо dHash-расстояние как fallback.
            """
            # ВАЖНО: этот метод вызывается из GUI-потока для каждой пары каждой
            # группы. Читать dHash с диска здесь нельзя — на 500 тыс. пар это
            # часы блокировки интерфейса (фактический завис после поиска).
            # Используем только уже посчитанные в памяти значения.
            if self._new_ctrl is not None:
                pct = self._new_ctrl.pair_pct.get((a, b))
                if pct is not None:
                    return pct * 100.0 if pct <= 1.0 else pct
                # точные дубликаты: одинаковый pHash из контроллера
                ph = self._new_ctrl.phash_by_path
                ha, hb = ph.get(a), ph.get(b)
                if ha and hb and ha == hb:
                    return 100.0

            # Реальные похожести из кэша результатов (после перезапуска).
            if self._cache_scores:
                va = self._cache_scores.get(a)
                if va is not None and va == self._cache_scores.get(b):
                    return va

            # Fallback на старый снимок хешей (уже в памяти, без диска)
            snap = getattr(self, "_snap", None)
            if snap is not None:
                d_snap = snap.distance_paths(a, b)
                if d_snap is not None:
                    return similarity_pct(d_snap)
            return None

        def _is_feature_only(self, a: str, b: str) -> bool:
            """В новом конвейере признаки уже учтены при построении групп."""
            return False

        def _mtime_of(self, path: str) -> int:
            info = self._info.get(path)
            return info.get("mtime", 0) if info else 0

        def _ensure_info(self, groups):
            from app.duplicates_util import fill_missing_dimensions

            need = [p for g in groups for p in g if p not in self._info]
            if need:
                self._info.update(self.catalog.photo_infos(need))
            fill_missing_dimensions(self.catalog, self._info, [p for g in groups for p in g])

        @staticmethod
        def _group_folder_label(paths: list[str], info: dict) -> str:
            return group_folder_label(paths, info)

        def _group_similarity_pct(self, paths: list[str]) -> float | None:
            ref = self._reference_of(paths, True)
            pcts = []
            for p in paths:
                if p != ref:
                    pct = self._pair_pct(ref, p)
                    if pct is not None:
                        pcts.append(pct)
            if not pcts:
                # Оценки нет: 0 % вводил в заблуждение при высоком пороге ползунка.
                return None
            return sum(pcts) / len(pcts)

        def _rule_reference(self, paths: list[str]) -> str:
            """Эталон по выбранному правилу (папка / более новая дата)."""
            mtime = self._mtime_of
            if self._ref_rule == "folder" and self.current_folder:
                cur = os.path.normpath(self.current_folder)
                in_scope = [
                    p for p in paths
                    if _is_within(self._info.get(p, {}).get("folder") or os.path.dirname(p), cur)
                ]
                if in_scope:
                    return max(in_scope, key=lambda p: (int(mtime(p) or 0), p))
            # mtime у копий часто совпадает до секунды: без детерминированного
            # tie-break эталон зависел от порядка файлов в группе.
            return max(paths, key=lambda p: (int(mtime(p) or 0), p))

        def _reference_of(self, paths: list[str], similar: bool | None = None) -> str:
            if similar is None:
                similar = self._tabs.currentIndex() == 1
            if similar and paths:
                return paths[0]
            return self._rule_reference(paths)

        def _real_group_pct(self, paths: list[str]) -> float | None:
            """Реальная (семантическая/верифицированная) похожесть группы в %.

            Берётся из попарной таблицы контроллера поиска либо из кэша,
            сохранённого в БД (колонка similarity). dHash-оценка тут НЕ годится:
            она не видит обрезанные/перекодированные копии и может давать 50 %
            для пары, которую ORB подтвердил на 92 %.
            Возвращает None, если реальных оценок для группы нет.
            """
            if not paths:
                return None
            ref = paths[0]
            vals: list[float] = []
            if self._new_ctrl is not None:
                vals = [
                    self._new_ctrl.pair_pct.get((ref, p))
                    for p in paths if p != ref
                ]
                vals = [v for v in vals if v is not None]
                vals = [v * 100.0 if v <= 1.0 else v for v in vals]
            if not vals:
                # Контроллер без оценок для этой группы (например, только что
                # создан, а группа загружена из кэша) — берём сохранённые проценты.
                cached = [self._cache_scores.get(p) for p in paths if p != ref]
                if cached and all(v is not None for v in cached):
                    return sum(cached) / len(cached)
                return None
            return sum(vals) / len(vals)

        def _recluster(self):
            """Пересобрать группы с текущим порогом (без повторного поиска)."""
            if self.searching:
                return
            src = self._cluster()
            # Жёсткое отсечение по ползунку: группа показывается, только если её
            # реальная похожесть (семантика/ORB) не ниже значения ползунка.
            # Группы без оценки не показываем: пользователь видит 83 % и ждёт
            # именно 83+ %, а не набор «неизвестно» + «90 %».
            min_pct = similarity_pct(self._threshold)
            kept = []
            for g in src:
                real = self._real_group_pct(g)
                if real is not None and real > 0 and real >= min_pct:
                    kept.append(g)
            self.similar_groups = kept
            self._ensure_info(self.similar_groups)
            self._rebuild_groups()
