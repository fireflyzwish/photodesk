"""Контроллер поиска дубликатов: состояние и тяжёлая логика.

Инкапсулирует состояние поиска; ``DuplicatesPage`` владеет им через
свойства-делегаты и отвечает за UI.
"""

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, Signal

from app.duplicates_util import pair_key as _pair_key
from app.features import FeatureStore, compute_pairs, feature_pct
from app.hashindex import (
    Cancelled,
    HashSnapshot,
    cluster_edges,
    compute_edges,
    expected_recall,
    format_dhash,
    lsh_edges,
)
from app.hashing import (
    SIMILAR_MAX_DISTANCE,
    TooManyMatches,
    dhash_file,
    group_exact,
    sha256_file,
    similarity_pct,
)
from app.paths import is_under as _is_within

logger = logging.getLogger(__name__)


# Устаревший контроллер: оставлен только для обратной совместимости с тестами.
# Новый единственный конвейер поиска дубликатов — DuplicateSearchController
# (app/duplicate_search.py). Не использовать в новом коде.
HASH_WORKERS = 4
INLINE_HASH_LIMIT = 3000
FEATURES_MAX_PHOTOS = 30000

# Промежуточное сохранение: как часто отдавать в UI уже найденные группы,
# пока поиск ещё идёт. Без этого на большой базе (сотни тысяч фото) результат
# появлялся только в самом конце — а поиск может длиться часами.
PARTIAL_SAVE_INTERVAL = 4.0  # секунд
# Пересборка групп похожих (cluster_edges по сотням тысяч связей) заметно
# дороже сохранения: на реальной базе это несколько секунд, поэтому во время
# проверки пар обновляем её реже.
PARTIAL_CLUSTER_INTERVAL = 60.0  # секунд

# Пары с таким расстоянием dHash считаем одним и тем же кадром и не проверяем
# признаками. Всё, что дальше (до порога пользователя), проверяется ORB:
# 64-битный dHash при 89 % (7 бит) склеивает разные сцены с похожей
# композицией (человек и кот), ORB такие пары отсеивает.
TRUSTED_DISTANCE = 2

# Дешёвый предфильтр перед ORB: коэффициент Бхаттачарьи цветовых гистограмм.
# Замер на реальной базе: подтверждённые пары имеют ≥ 0.83 (медиана 0.99),
# ложные — медиана 0.50; порог 0.80 отсекает ~97 % ложных пар без ORB.
HIST_PREFILTER = 0.80


class DuplicatesController(QObject):
    phaseChanged = Signal(str)
    progressChanged = Signal(int, int, str)
    exactReady = Signal(list)
    similarReady = Signal(list)
    finished = Signal(bool)

    def __init__(self, catalog, thumbs_dir, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.thumbs_dir = thumbs_dir

        self.exact_groups: list[list[str]] = []
        self.similar_groups: list[list[str]] = []
        self.deleted_paths: list[str] = []
        self.searching = False
        self._searched_once = False
        self._info: dict[str, dict] = {}
        self._snap: HashSnapshot | None = None
        self._edges = None
        self._edges_filtered = None
        self._hash_note = ""
        self._feature_note = ""
        self._partial_note = ""
        self._feature_inliers: dict[tuple[str, str], int] = {}
        # пары, которые ORB уже проверил и отверг: при повторной проверке
        # (сдвиг ползунка, включение признаков) не тратим на них время
        self._feature_rejected: set[tuple[str, str]] = set()
        self._features = None
        self._too_many = False
        self._cand_count = 0
        self._features_on = False
        self._features_done = False
        self._ref_rule = "folder"
        self._checked: set[str] = set()
        self._cancel = threading.Event()
        self._thread = None
        self._was_cancelled = False
        self._last_exact_on = True
        self._last_similar_on = True
        self._grid_syncing = False
        self._selected_path = None
        self._threshold = SIMILAR_MAX_DISTANCE
        self._sort = "name"
        self._sort_desc = False
        self.current_folder = None
        self.tabs: Any = None  # страница дубликатов подставляет QTabWidget

        # сигналы-прокси для совместимости со старым кодом страницы
        from app.views.duplicates import _SearchSignals

        self._sig = _SearchSignals()
        # перенаправляем в новые сигналы контроллера
        self._sig.phase.connect(self.phaseChanged)
        self._sig.progress.connect(self.progressChanged)
        self._sig.exactReady.connect(self.exactReady)
        self._sig.similarReady.connect(self.similarReady)
        self._sig.finished.connect(self.finished)

    # --- перенесённые методы (шаг 3) ---
    def _hash_distance(self, a: str, b: str) -> int | None:
        return self._snap.distance_paths(a, b) if self._snap is not None else None

    def _pair_pct(self, a: str, b: str) -> float | None:
        """Похожесть пары в %: лучшее из dHash и сопоставления признаков."""
        pct = None
        d = self._hash_distance(a, b)
        if d is not None:
            pct = similarity_pct(d)
        n = self._feature_inliers.get(_pair_key(a, b))
        if n:
            pct = max(pct or 0.0, feature_pct(n))
        return pct

    def _is_feature_only(self, a: str, b: str) -> bool:
        """Пара связана только по признакам: dHash её не объединил бы."""
        if _pair_key(a, b) not in self._feature_inliers:
            return False
        d = self._hash_distance(a, b)
        return d is None or d > self._threshold

    def _mtime_of(self, path: str) -> int:
        info = self._info.get(path)
        if info:
            return info.get("mtime", 0)
        if self._snap is not None:
            i = self._snap.index_of(path)
            if i is not None:
                return int(self._snap.mtimes[i])
        return 0

    def _ensure_info(self, groups):
        """Подгрузить сведения (папка, размер, превью) о файлах найденных групп."""
        need = [p for g in groups for p in g if p not in self._info]
        if need:
            self._info.update(self.catalog.photo_infos(need))
        # разрешение может отсутствовать и у файлов, которые уже были в
        # self._info с прошлого поиска: проверяем все пути групп, а не только
        # впервые добавленные
        for group in groups:
            for p in group:
                info = self._info.get(p)
                if info is None or info.get("width"):
                    continue
                try:
                    from PIL import Image

                    with Image.open(p) as im:
                        w, h = im.size
                except Exception:
                    # PIL не понимает часть форматов — пробуем Qt-читатель
                    try:
                        from PySide6.QtGui import QImageReader

                        size = QImageReader(p).size()
                        if not size.isValid():
                            continue
                        w, h = size.width(), size.height()
                    except Exception:
                        logger.debug("не удалось прочитать разрешение: %s", p, exc_info=True)
                        continue
                info["width"] = w
                info["height"] = h
                self.catalog.update_photo_dimensions(p, w, h)

    @staticmethod
    def _group_folder_label(paths: list[str], info: dict[str, dict]) -> str:
        folders = sorted({info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths})
        if not folders:
            return "Неизвестно"
        if len(folders) == 1:
            return os.path.basename(folders[0]) or folders[0]
        common = os.path.commonpath([f for f in folders if f])
        return os.path.basename(common) or common

    def _group_similarity_pct(self, paths: list[str]) -> float:
        ref = self._reference_of(list(paths), True)
        pcts = [
            pct for p in paths
            if p != ref and (pct := self._pair_pct(ref, p)) is not None
        ]
        if not pcts:
            # Нет реальных значений сходства — возвращаем 0.0 вместо захардкоженного 100%
            return 0.0
        return sum(pcts) / len(pcts)



    # --- ещё перенесённые методы ---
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
        """Эталон группы. У похожих это центр звезды (первый путь): с ним
        сравниваются все остальные, поэтому проценты везде согласованы."""
        if similar is None:
            similar = self.tabs is not None and self.tabs.currentIndex() == 1
        if similar and paths:
            return paths[0]
        return self._rule_reference(paths)



    # --- перенесённые методы (шаг 4) ---
    def _feature_edges(self) -> list[tuple[str, str, float]]:
        """Пары по признакам вместе с их сходством в % (для сравнения с порогом)."""
        if not self._features_on:
            return []
        return [(a, b, feature_pct(n)) for (a, b), n in self._feature_inliers.items()]

    def _cluster(self) -> list[list[str]]:
        """Группы вокруг эталона по готовым связям; эталон — первый путь в группе."""
        self._too_many = False
        snap = self._snap
        edges = self._edges
        if self._features_on and self._edges_filtered is not None:
            # пограничные пары уже проверены ORB — показываем отфильтрованные
            edges = self._edges_filtered
        if snap is None or edges is None:
            return []
        _max_d, ii, jj, dd = edges
        alive = snap.alive
        live = alive[ii] & alive[jj]  # удалённые файлы в группы не возвращаются
        if not live.all():
            ii, jj, dd = ii[live], jj[live], dd[live]
        extra = []
        if self._features_on:
            for (a, b), n in self._feature_inliers.items():
                i, j = snap.index_of(a), snap.index_of(b)
                if i is not None and j is not None and alive[i] and alive[j]:
                    extra.append((i, j, feature_pct(n)))
        try:
            groups = cluster_edges(
                len(snap), (ii, jj, dd), self._threshold, extra, self._prefer_idx
            )
        except TooManyMatches:
            self._too_many = True  # порог слишком мягкий — покажем подсказку
            return []
        # одиночные фото — не дубликаты; не тащим их в UI и в кэш
        return [
            [snap.paths[i] for i in g] for g in groups if len(g) >= 2
        ]

    def _prefer_idx(self, idxs: list[int]) -> int:
        """Выбор эталона среди равноправных кандидатов по правилу пользователя."""
        assert self._snap is not None  # выбор эталона идёт только по готовому снимку
        paths = [self._snap.paths[i] for i in idxs]
        return idxs[paths.index(self._rule_reference(paths))]



    # --- ещё перенесённые методы (шаг 5) ---
    def _run_search(self, scope, rebuild: bool = False, use_features: bool = False):
        cancelled = False
        try:
            self._sig.phase.emit("Чтение базы…")
            snap = HashSnapshot.from_rows(self.catalog.search_rows(scope))
            if rebuild:
                snap.has[:] = False  # всё считаем заново
            self._snap = snap
            # новый снимок — старые подтверждения/отказы к нему не относятся
            self._feature_rejected = set()
            cancelled = self._run_exact(snap, rebuild)
            if not cancelled:
                cancelled = self._run_similar(snap, rebuild, use_features)
        except Exception:
            logger.exception("duplicate search failed")
            cancelled = True
        self._sig.finished.emit(cancelled)

    def _run_exact(self, snap: HashSnapshot, rebuild: bool = False) -> bool:
        # кандидаты в точные дубликаты — файлы с «близнецом» по размеру
        _u, inv, counts = np.unique(snap.sizes, return_inverse=True, return_counts=True)
        cand = np.flatnonzero(counts[inv] >= 2).tolist()
        total = len(cand)
        self._cand_count = total
        head = "Перехеширование" if rebuild else "Точные"
        self._sig.phase.emit(f"{head}: хеширование · {total}")
        cached = {} if rebuild else self.catalog.sha_cache([snap.paths[i] for i in cand])
        entries: list[tuple[str, str]] = []
        todo: list[tuple[str, int, int]] = []
        for i in cand:
            p = snap.paths[i]
            size, mtime = int(snap.sizes[i]), int(snap.mtimes[i])
            row = cached.get(p)
            if row and row[0] == size and row[1] == mtime:
                entries.append((p, row[2]))
            else:
                todo.append((p, size, mtime))
        done = total - len(todo)
        pending: list[tuple] = []
        last_emit = time.monotonic()
        for batch in self._pool_results(todo, lambda t: sha256_file(t[0])):
            for (p, size, mtime), sha in batch:
                if sha:
                    entries.append((p, sha))
                    pending.append((p, size, mtime, sha, None))
            self._flush(pending)
            done += len(batch)
            self._sig.progress.emit(done, total, os.path.basename(batch[-1][0][0]))
            # промежуточная отдача: на большой базе хеширование идёт долго,
            # а найденные точные дубликаты должны сохраняться по ходу
            now = time.monotonic()
            if now - last_emit >= PARTIAL_SAVE_INTERVAL:
                last_emit = now
                partial = group_exact(entries)
                if partial:
                    self._sig.exactReady.emit(partial)
        # Даже при отмене сохраняем частичный результат: все батчи, которые
        # успели досчитаться, уже попали в entries (flush сделан в цикле).
        groups = group_exact(entries)
        if groups:
            self._sig.exactReady.emit(groups)
        if self._cancel.is_set():
            return True
        return False

    def _run_similar(
        self, snap: HashSnapshot, rebuild: bool = False, use_features: bool = False
    ) -> bool:
        missing = np.flatnonzero(~snap.has).tolist()
        if missing and (rebuild or len(missing) <= INLINE_HASH_LIMIT):
            head = "Перехеширование" if rebuild else "Похожие"
            self._sig.phase.emit(f"{head}: хеши изображений · {len(missing)}")
            pending: list[tuple] = []
            done = 0
            for batch in self._pool_results(missing, lambda i: dhash_file(snap.paths[i])):
                for i, hashes in batch:
                    p, size, mtime = snap.paths[i], int(snap.sizes[i]), int(snap.mtimes[i])
                    if hashes:
                        snap.H[i] = np.array([int(h, 16) for h in hashes], dtype=np.uint64)
                        snap.has[i] = True
                        pending.append((p, size, mtime, None, format_dhash(hashes)))
                    else:
                        pending.append((p, size, mtime, None, ""))  # не читается — не повторяем
                self._flush(pending)
                done += len(batch)
                self._sig.progress.emit(done, len(missing), os.path.basename(snap.paths[batch[-1][0]]))
            if self._cancel.is_set():
                return True
        elif missing:
            self._hash_note = (
                f"Не захешировано {len(missing)} из {len(snap)} файлов — они не участвуют "
                "в поиске, их досчитает фоновое хеширование."
            )

        if not self._build_edges(snap, self._threshold):
            return True

        if use_features:
            # Пока ORB не проверил пограничные пары, показываем только надёжные
            # (dHash ≤ TRUSTED_DISTANCE): 89 % dHash сам по себе склеивает разные
            # сцены, и такие пары не должны попасть ни в UI, ни в кэш.
            self._partial_note = (
                "Идёт проверка похожих пар — результат может пополниться."
            )
            self._filter_edges_by_features(snap)
        # Сразу отдаём результат по dHash: связи уже построены, а проверка
        # признаками может идти очень долго. Так пользователь видит найденное
        # и оно сохраняется, даже если поиск потом прервётся.
        self._sig.similarReady.emit(self._cluster())
        if not use_features:
            return False

        # ORB-верификация пограничных пар. dHash на 64 битах при 89 % (7 бит)
        # склеивает разные сцены с похожей композицией (человек и кот), поэтому
        # всё, что дальше TRUSTED_DISTANCE, оставляем только при подтверждении
        # признаками. Идёт до долгого прохода по гистограммам: если его
        # прервут, ложные пары уже отсеяны.
        cancelled = self._verify_borderline_edges(snap)
        if cancelled or self._cancel.is_set():
            self._partial_note = (
                "Проверка похожих пар не завершена — часть совпадений могла "
                "не попасть в результат."
            )
            self._filter_edges_by_features(snap)
            self._sig.similarReady.emit(self._cluster())
            return True
        self._filter_edges_by_features(snap)
        self._sig.similarReady.emit(self._cluster())

        # Второй проход — кадрированные и масштабированные копии (ORB).
        self._partial_note = (
            "Идёт поиск кадрированных копий — результат может пополниться."
        )
        cancelled = self._compute_features(snap, rebuild)
        if cancelled or self._cancel.is_set():
            self._partial_note = (
                "Проход по кадрированным копиям не завершён — результат неполный."
            )
        else:
            self._partial_note = ""
        # Сохраняем найденные похожие даже при отмене (частичный результат).
        self._sig.similarReady.emit(self._cluster())
        return cancelled or self._cancel.is_set()

    def _build_edges(self, snap: HashSnapshot, max_d: int) -> bool:
        """Найти связи dHash по порогу max_d (индекс хешей). False — прервано."""
        self._edges_filtered = None
        idx = np.flatnonzero(snap.has & snap.alive)
        recall = expected_recall(len(idx), max_d)
        self._sig.phase.emit(f"Похожие: индекс хешей · {len(idx)}")
        try:
            ii, jj, dd = compute_edges(
                snap.H[idx], max_d,
                cancel=self._cancel.is_set,
                progress=lambda done, total: self._sig.progress.emit(done, total, ""),
            )
        except Cancelled:
            return False
        except TooManyMatches:
            # Для огромных баз полный перебор связей невозможен — связи по LSH-бакетам
            # (аварийный режим: часть слабых пар может не попасть в результат)
            idx = np.flatnonzero(snap.has & snap.alive)
            ii, jj, dd = lsh_edges(snap.H, idx, self._threshold)
            self._edges = (self._threshold, ii, jj, dd) if len(ii) else None
            self._too_many = True
            return True
        self._too_many = False
        self._edges = (max_d, idx[ii].astype(np.int32), idx[jj].astype(np.int32), dd)
        base = self._hash_note.split(" Приближённый поиск")[0]
        if recall < 0.97:
            base += (
                f" Приближённый поиск: при таком пороге находится около {recall * 100:.0f} % "
                "пар. Для полного результата поднимите порог."
            )
        self._hash_note = base.strip()
        return True

    def _filter_edges_by_features(self, snap: HashSnapshot):
        """Отбросить пограничные dHash-пары, не подтверждённые ORB.

        Пары с расстоянием ≤ TRUSTED_DISTANCE — практически один кадр, их не
        трогаем. Более слабые (до порога пользователя) оставляем, только если
        признаки ORB нашли согласованные точки: иначе 89 % dHash даёт ложные
        совпадения (разные сцены с похожей композицией).
        """
        edges = self._edges
        if edges is None:
            self._edges_filtered = None
            return
        _max_d, ii, jj, dd = edges
        if len(ii) == 0:
            self._edges_filtered = edges
            return
        keep = []
        for k in range(len(ii)):
            d = int(dd[k])
            if d <= TRUSTED_DISTANCE:
                keep.append(k)
                continue
            a, b = snap.paths[int(ii[k])], snap.paths[int(jj[k])]
            if _pair_key(a, b) in self._feature_inliers:
                keep.append(k)
        if len(keep) == len(ii):
            self._edges_filtered = edges
            return
        keep_arr = np.asarray(keep, dtype=np.int64)
        if len(keep_arr) == 0:
            self._edges_filtered = (_max_d, ii[:0], jj[:0], dd[:0])
        else:
            self._edges_filtered = (_max_d, ii[keep_arr], jj[keep_arr], dd[keep_arr])

    def _feature_store(self) -> FeatureStore:
        if self._features is None:
            from app.features import default_features_dir

            self._features = FeatureStore(
                default_features_dir(self.catalog, self.thumbs_dir)
            )
        return self._features

    def _verify_borderline_edges(self, snap: HashSnapshot) -> bool:
        """ORB-проверка пограничных dHash-пар; True — прервано.

        Для каждой пары с расстоянием TRUSTED_DISTANCE < d ≤ порога считаем
        согласованные ключевые точки. Подтверждённые пары попадают в
        ``_feature_inliers`` (и потом остаются в связях), неподтверждённые
        отбрасывает ``_filter_edges_by_features``. По ходу проверки отдаём
        промежуточные группы, чтобы они сохранялись.
        """
        edges = self._edges
        if edges is None:
            return False
        _max_d, ii, jj, dd = edges
        if len(ii) == 0:
            return False
        todo: list[tuple[int, int]] = []
        for k in range(len(ii)):
            d = int(dd[k])
            if d <= TRUSTED_DISTANCE:
                continue
            a = snap.paths[int(ii[k])]
            b = snap.paths[int(jj[k])]
            if _pair_key(a, b) in self._feature_inliers:
                continue
            if _pair_key(a, b) in self._feature_rejected:
                continue
            todo.append((int(ii[k]), int(jj[k])))
        if not todo:
            return False

        store = self._feature_store()
        self._sig.phase.emit(f"Проверка похожих пар · {len(todo)}")

        def _check(pair: tuple[int, int]) -> int:
            i, j = pair
            pa, pb = snap.paths[i], snap.paths[j]
            if not store.prepare(pa, int(snap.sizes[i]), int(snap.mtimes[i])):
                return 0
            if not store.prepare(pb, int(snap.sizes[j]), int(snap.mtimes[j])):
                return 0
            ha = store.hists.get(pa)
            hb = store.hists.get(pb)
            if ha is None or hb is None or ha.shape != hb.shape:
                return 0
            if float(np.dot(ha, hb)) < HIST_PREFILTER:
                return 0  # разные сцены — ORB не тратим
            return store.match_pair(pa, pb)

        total = len(todo)
        chunk = 64
        last_emit = time.monotonic()
        with ThreadPoolExecutor(HASH_WORKERS) as pool:
            for start in range(0, total, chunk):
                if self._cancel.is_set():
                    return True
                part = todo[start:start + chunk]
                results = list(pool.map(_check, part))
                for (i, j), inl in zip(part, results, strict=False):
                    key = _pair_key(snap.paths[i], snap.paths[j])
                    if inl:
                        self._feature_inliers[key] = inl
                    else:
                        self._feature_rejected.add(key)
                done = start + len(part)
                self._sig.progress.emit(
                    done, total, os.path.basename(snap.paths[part[-1][1]])
                )
                now = time.monotonic()
                if now - last_emit >= PARTIAL_CLUSTER_INTERVAL:
                    last_emit = now
                    # показываем только уже подтверждённые пары: непроверенные
                    # пограничные совпадения не должны попасть ни в UI, ни в кэш
                    self._filter_edges_by_features(snap)
                    self._sig.similarReady.emit(self._cluster())
        return False

    def _compute_features(self, snap: HashSnapshot, force: bool = False) -> bool:
        """Проход по признакам ORB; возвращает True, если его прервали."""
        if len(snap) > FEATURES_MAX_PHOTOS:
            # область слишком велика для одного прохода — режем на чанки по 30 000
            # и объединяем признаки: раньше такие папки просто пропускались
            accumulated = dict(self._feature_inliers)  # уже подтверждённые пары
            cancelled = False
            for start in range(0, len(snap), FEATURES_MAX_PHOTOS):
                sub = HashSnapshot.__new__(HashSnapshot)
                sub.paths = snap.paths[start:start + FEATURES_MAX_PHOTOS]
                sub.sizes = snap.sizes[start:start + FEATURES_MAX_PHOTOS]
                sub.mtimes = snap.mtimes[start:start + FEATURES_MAX_PHOTOS]
                sub.H = snap.H[start:start + FEATURES_MAX_PHOTOS]
                sub.has = snap.has[start:start + FEATURES_MAX_PHOTOS]
                sub.alive = snap.alive[start:start + FEATURES_MAX_PHOTOS]
                cancelled = self._compute_features(sub, force)
                accumulated.update(self._feature_inliers)
                self._feature_inliers = accumulated
                if cancelled:
                    break
            self._feature_note = (
                f"Кадрированные копии: область разбита на части по {FEATURES_MAX_PHOTOS} фото "
                "(поиск медленнее, но полный)."
            )
            self._features_done = not cancelled
            return cancelled
        self._feature_note = ""
        store = self._feature_store()
        pairs, cancelled = compute_pairs(
            store, snap.photo_dicts(), self._cancel.is_set,
            self._sig.phase.emit, self._sig.progress.emit, force=force,
        )
        # Не затираем пары, подтверждённые ORB-проверкой пограничных dHash-связей:
        # иначе отфильтрованные ложные совпадения вернулись бы обратно.
        self._feature_inliers.update({_pair_key(a, b): n for a, b, n in pairs})
        self._features_done = not cancelled
        return cancelled

    def _run_feature_pass(self):
        cancelled = False
        try:
            if self._features_on:
                self._partial_note = (
                    "Идёт проверка похожих пар — результат может пополниться."
                )
            cancelled = self._compute_features(self._snap)
            if not cancelled and not self._cancel.is_set():
                cancelled = self._verify_borderline_edges(self._snap)
            if cancelled or self._cancel.is_set():
                self._partial_note = (
                    "Проверка не завершена — часть совпадений могла не попасть "
                    "в результат."
                )
            else:
                self._partial_note = ""
            # неподтверждённые пограничные пары не показываем даже при отмене
            if self._features_on:
                self._filter_edges_by_features(self._snap)
            self._sig.similarReady.emit(self._cluster())
        except Exception:
            logger.exception("duplicate search failed")
            cancelled = True
        self._sig.finished.emit(cancelled)

    def _run_edge_pass(self):
        """Досчитать связи для более мягкого порога (слайдер сдвинут влево)."""
        cancelled = False
        try:
            cancelled = not self._build_edges(self._snap, self._threshold)
            if self._features_on:
                if not cancelled:
                    self._partial_note = (
                        "Идёт проверка похожих пар — результат может пополниться."
                    )
                    self._filter_edges_by_features(self._snap)
                    self._sig.similarReady.emit(self._cluster())
                    cancelled = self._verify_borderline_edges(self._snap)
                if cancelled or self._cancel.is_set():
                    self._partial_note = (
                        "Поиск прерван — часть совпадений могла не попасть "
                        "в результат."
                    )
                else:
                    self._partial_note = ""
                self._filter_edges_by_features(self._snap)
            self._sig.similarReady.emit(self._cluster())
        except Exception:
            logger.exception("duplicate search failed")
            cancelled = True
        self._sig.finished.emit(cancelled)



    # --- ещё перенесённые методы ---
    def _flush(self, pending: list[tuple]):
        if pending:
            self.catalog.hash_cache_put_many(pending)
            pending.clear()

    def _pool_results(self, items: list, fn, chunk: int = 64):
        """Результаты fn(item) пачками через пул потоков; останавливается по _cancel.

        Чтение файлов и декодирование освобождают GIL, поэтому потоки реально
        ускоряют хеширование.
        """
        with ThreadPoolExecutor(HASH_WORKERS) as pool:
            for s in range(0, len(items), chunk):
                if self._cancel.is_set():
                    return
                part = items[s:s + chunk]
                yield list(zip(part, pool.map(fn, part), strict=False))
