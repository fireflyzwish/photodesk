"""Многоуровневый поиск дубликатов и похожих фото (3 этапа).

Этап А — предварительная фильтрация: pHash + временные окна burst-серий.
Этап Б — семантические эмбеддинги: косинусное сходство (> 85%).
Этап В — геометрическая верификация: ORB + RANSAC + детекция лиц/объектов + IoU.

Все тяжелые вычисления выполняются в фоновых задачах с поддержкой отмены.
Результаты кэшируются в БД (таблица photo_semantic + duplicate_cache_groups).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QObject, Signal

from app.ann import ann_candidates
from app.catalog import Catalog
from app.duplicates_persistence import DuplicateSearchPersistenceMixin
from app.duplicates_semantic import DuplicateSearchSemanticMixin
from app.duplicates_util import (
    DEFAULT_KNN_K,
    DEFAULT_MAX_VERIFY_PAIRS,  # noqa: F401 re-export: импортируются тестами и settings_dialog
    _format_eta,
    cluster_verified_pairs,
)
from app.duplicates_verify import DuplicateSearchVerifyMixin
from app.hashing import group_exact, sha256_file
from app.perceptual import (
    BURST_WINDOW_S,
    burst_candidate_pairs,
    hamming_distance_hex,
    phash_candidate_pairs,
    phash_candidate_pairs_numpy,
)

# Пары с таким pHash-расстоянием — почти точные копии: ORB-верификация
# для них избыточна и просто умножает время работы на миллионы.
NEAR_DUP_PHASH = 10
# Ограничение размера группы: связный компонент из top-K рёбер может
# вырасти до десятков тысяч фото (A~B, B~C, ...). Реальные дубликаты —
# компактные кластеры, поэтому компонент разрезается на куски.
from app.semantic import (
    FACE_IOU_THRESHOLD,
    cosine_similarity,
)

logger = logging.getLogger(__name__)
# Метка загруженной версии: позволяет по photodesk.log сразу понять,
# запущен ли код с прогрессом ANN и частичным результатом при отмене.
logger.info("duplicate_search: ANN-прогресс и partial-on-cancel включены (F.32)")

# --------------------------------------------------------------------------- режимы поиска

SEARCH_MODE_IDENTICAL = "identical"   # строгий pHash + точные дубли
SEARCH_MODE_SIMILAR = "similar"       # семантические эмбеддинги + лица/объекты

SEARCH_MODES = {
    SEARCH_MODE_IDENTICAL: "Идентичные и почти идентичные",
    SEARCH_MODE_SIMILAR: "Похожие кадры / Серии (разные позы)",
}

# Пороги
IDENTICAL_PHASH_TOLERANCE = 3      # строгий pHash для режима "идентичные"
SIMILAR_PHASH_TOLERANCE = 16     # мягкий pHash для режима "похожие" (был 12, увеличен для захвата пар типа d11/d12 с dist=14)
SEMANTIC_COSINE_MIN = 0.85         # косинусное сходство для этапа Б
ORB_MIN_INLIERS = 15               # минимум согласованных точек ORB
# предел полного перебора пар в семантическом фоллбэке (O(n²)); выше — ANN/LSH
MAX_SEMANTIC_FALLBACK = 3000


def _vector_set_signature(items: list[dict]) -> bytes:
    """Подпись множества векторов (path, mtime, size) для кэша ANN-индекса.

    Считается по уже загруженным записям; blake2b быстрой на ~100k+ путей.
    Любая смена пути/времени/размера (новая фото, правка, переиндексация)
    меняет подпись — кэш ANN инвалидируется сам, без явного сброса.

    Сортировка по path гарантирует стабильную подпись независимо от
    порядка строк в БД (ORDER BY не гарантирован).
    """
    import hashlib

    h = hashlib.blake2b(digest_size=16)
    for r in sorted(items, key=lambda x: str(x.get("path") or "")):
        h.update(str(r.get("path") or "").encode("utf-8", "surrogateescape"))
        h.update(b"\x00")
        try:
            m = int(r.get("mtime") or 0)
        except (TypeError, ValueError):
            m = 0
        h.update(m.to_bytes(8, "little", signed=True))
        try:
            s = int(r.get("size") or 0)
        except (TypeError, ValueError):
            s = 0
        h.update(s.to_bytes(8, "little", signed=True))
    return h.digest()


def semantic_threshold_from_similarity(percent: float) -> float:
    """Перевести порог ползунка (сходство dHash в %) в косинусный порог этапа Б.

    Это разные шкалы: 50 % dHash — мягкое совпадение, а косинус 0.50 — шум.
    Раньше значение ползунка делили на 100 и получали 0.50 вместо 0.85,
    из-за чего этап Б пропускал огромное число ложных пар и тратил время
    на их геометрическую проверку. Диапазон 0.70..0.95 сохраняет результат
    настройки «строже/мягче», не превращая её в фиктивный косинус.
    """
    pct = min(100.0, max(0.0, float(percent)))
    return round(0.70 + 0.25 * (pct / 100.0), 4)




@dataclass
class SearchConfig:
    mode: str = SEARCH_MODE_SIMILAR
    scope: str | None = None        # None = вся библиотека, иначе путь папки
    use_faces: bool = True          # приоритет зон лиц
    use_objects: bool = True        # детекция объектов как fallback
    max_photos: int = 200000        # предел области поиска
    # как часто (сек) сбрасывать найденные пары в БД, не дожидаясь конца поиска
    checkpoint_interval: float = 15.0
    rebuild: bool = False           # при True — форсировать пересчёт dHash даже если в кэше
    embedding_space: str = "semantic"  # "semantic" (OpenCV) или "dinov2_small"

    # Этап А
    phash_tolerance: int = SIMILAR_PHASH_TOLERANCE
    burst_window_s: float = BURST_WINDOW_S

    # Этап Б
    semantic_threshold: float = SEMANTIC_COSINE_MIN

    # Этап В
    orb_min_inliers: int = ORB_MIN_INLIERS
    face_iou_threshold: float = FACE_IOU_THRESHOLD


@dataclass
class SearchResult:
    exact_groups: list[list[str]] = field(default_factory=list)
    similar_groups: list[list[str]] = field(default_factory=list)
    cancelled: bool = False
    phase: str = ""
    progress: tuple[int, int, str] = (0, 0, "")


class DuplicateSearchController(DuplicateSearchPersistenceMixin, DuplicateSearchSemanticMixin, DuplicateSearchVerifyMixin, QObject):
    """Контроллер 3-этапного поиска дубликатов.

    Сигналы испускаются из фонового потока, но Qt доставляет их в GUI-поток
    через QueuedConnection, поэтому все слоты (обработчики в DuplicatesPage)
    безопасно работают с виджетами.
    """

    phaseChanged = Signal(str)
    progressChanged = Signal(int, int, str)
    finished = Signal(bool)

    def __init__(self, catalog: Catalog, thumbs_dir: str, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.thumbs_dir = thumbs_dir
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._pause.set()  # not paused by default
        self._thread: threading.Thread | None = None
        self._searching = False
        # Ошибка последнего запуска (None — поиск не падал). Отдельно от
        # finished(True): сбой не должен выглядеть как отмена пользователем.
        self.last_error: str | None = None

        # Результаты
        self.exact_groups: list[list[str]] = []
        self.similar_groups: list[list[str]] = []
        self._info: dict[str, dict] = {}
        self.pair_pct: dict[tuple[str, str], float] = {}
        self.phash_by_path: dict[str, str] = {}
        # Время последнего чекпойнта и уже сохранённые пары: чекпойнт
        # дописывает только новое и не переписывает таблицу целиком
        self._last_checkpoint: float = 0.0
        self._persisted_pairs: set[tuple[str, str]] = set()
        self._checkpoint_interval: float = SearchConfig.checkpoint_interval
        # Большие библиотеки не загружают все эмбеддинги в память: храним
        # только пути/флаги, а вектора подтягиваем по мере надобности.
        self._lazy_semantic = False
        self._emb_cache: OrderedDict[str, object] = OrderedDict()
        self._emb_cache_max = 4096
        # Пространство поиска для lazy-загрузки (semantic vs dinov2_small).
        self._search_space = "semantic"

    def _embedding(self, path: str):
        """Ленивый доступ к эмбеддингу с маленьким LRU-кэшем.

        Для semantic-пространства читает из photo_semantic.get_embedding,
        для DINOv2 — photo_embeddings.get_space_embedding.
        """
        cached = self._emb_cache.get(path)
        if cached is not None:
            self._emb_cache.move_to_end(path)
            return cached
        if self._search_space == "semantic":
            value = self.catalog.get_embedding(path)
        else:
            from app import onnx_embeddings as ml

            spec = ml.resolve_spec(self._search_space)
            if spec is None:
                value = None
            else:
                try:
                    version = ml.model_version(spec=spec)
                except TypeError:
                    version = ml.model_version()
                value = self.catalog.get_space_embedding(path, spec.space, version)
        self._emb_cache[path] = value
        if len(self._emb_cache) > self._emb_cache_max:
            self._emb_cache.popitem(last=False)
        return value

    # ------------------------------------------------------------------ API

    def start(self, config: SearchConfig):
        """Запустить поиск в фоновом потоке."""
        if self._searching:
            return
        self._cancel.clear()
        self._pause.set()
        self._searching = True
        self.last_error = None
        self._persisted_pairs.clear()
        self._ann_candidates: set[tuple[str, str]] | None = None
        self._limit_warned = False
        self._last_checkpoint = 0.0
        try:
            self._checkpoint_interval = max(1.0, float(config.checkpoint_interval))
        except Exception:
            self._checkpoint_interval = SearchConfig.checkpoint_interval
        self._emit_phase("Подготовка…")
        self._thread = threading.Thread(target=self._run, args=(config,), daemon=True)
        self._thread.start()

    def stop(self):
        """Запросить отмену поиска."""
        self._cancel.set()
        self._pause.set()  # ensure thread can exit if paused

    def stop_and_wait(self, timeout: float = 5.0) -> bool:
        """Отменить поиск и дождаться завершения потока.

        ``stop()`` только выставляет флаг; без ожидания демон-поток продолжает
        писать в каталог и эмитить сигналы уже после закрытия окна.
        """
        self.stop()
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def pause(self):
        """Приостановить поиск."""
        self._pause.clear()

    def resume(self):
        """Возобновить поиск."""
        self._pause.set()

    @property
    def searching(self) -> bool:
        return self._searching

    @property
    def is_paused(self) -> bool:
        return not self._pause.is_set()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _emit_phase(self, text: str):
        try:
            self.phaseChanged.emit(text)
        except Exception:
            pass

    def _emit_progress(self, done: int, total: int, name: str):
        try:
            self.progressChanged.emit(done, total, name)
        except Exception:
            pass

    @staticmethod
    def _progress_text(done: int, total: int, started: float, label: str) -> str:
        """Единый формат прогресса с оценкой оставшегося времени."""
        rate = done / max(0.1, time.monotonic() - started)
        eta = _format_eta((total - done) / max(0.01, rate))
        return f"{label} · ≈{eta} · {rate:.0f}/с"

    def _emit_finished(self, cancelled: bool):
        try:
            self.finished.emit(cancelled)
        except Exception:
            pass

    # ------------------------------------------------------------------ конвейер

    def _run(self, config: SearchConfig):
        self._last_scope = config.scope
        self._last_threshold = config.phash_tolerance
        # Смена пространства поиска — сбрасываем LRU-кэш эмбеддингов,
        # иначе записи из прошлого поиска (semantic vs DINOv2) будут
        # использованы с неправильным загрузчиком.
        if self._search_space != config.embedding_space:
            self._emb_cache.clear()
        self._search_space = config.embedding_space
        finished_emitted = False

        def finish(cancelled: bool):
            # Ранние return при отмене не должны оставлять UI в состоянии
            # «поиск идёт»: finished — единственный сигнал, который снимает
            # блокировку контролов и подтягивает частичные результаты.
            nonlocal finished_emitted
            if not finished_emitted:
                finished_emitted = True
                self._emit_finished(cancelled)

        # Хвосты прерванных аварийных поисков этой области не должны
        # смешиваться с новым результатом: чистим частичные группы.
        try:
            self.catalog.drop_partial_duplicate_cache(config.scope)
        except Exception:
            logger.debug("partial duplicate cache cleanup failed", exc_info=True)
        self._persisted_pairs.clear()
        try:
            # 0. Точные копии — по SHA-256, независимо от выбранного
            # пространства эмбеддингов (DINOv2/OpenCV). Раньше точные группы
            # выводились из совпадения pHash, которого в DINOv2-режиме вообще
            # не было, и вкладка «Точные» оставалась пустой.
            exact_groups, exact_cancelled = self._compute_exact_groups(
                config.scope, rebuild=config.rebuild
            )
            self.exact_groups = exact_groups
            if exact_cancelled:
                self._partial_save(self.exact_groups, [], final=True)
                return

            self._emit_phase("Этап А: индексация pHash и времени…")
            # 1. Загружаем/пересчитываем семантические данные для области
            semantic_items = self._load_or_compute_semantic(
                config.scope, rebuild=config.rebuild, space=config.embedding_space
            )
            self._pause.wait()
            if self._cancel.is_set():
                return

            # 2. Этап А: предварительные кандидаты (pHash + burst)
            self._emit_phase("Этап А: предварительные кандидаты…")
            candidate_pairs = self._stage_a_candidates(semantic_items, config)
            self._pause.wait()
            if self._cancel.is_set():
                return
            self._emit_progress(len(candidate_pairs), 0, f"{len(candidate_pairs)} пар")

            # 3. Этап Б: семантические эмбеддинги
            self._emit_phase("Этап Б: семантические эмбеддинги…")
            semantic_pairs = self._stage_b_semantic(semantic_items, candidate_pairs, config)
            self._pause.wait()
            if self._cancel.is_set():
                # Сохраняем уже найденные семантические пары перед выходом
                self._replace_partial_pairs(semantic_pairs)
                return

            # pHash известен до этапа В: близкие пары — почти точные копии,
            # их не нужно гнать через дорогой ORB/Haar/RANSAC.
            self.phash_by_path = {
                r["path"]: r["phash"] for r in semantic_items if r.get("phash")
            }
            direct_pairs: list[tuple[str, str, float, dict]] = []
            need_verify: list[tuple[str, str, float]] = []
            for a, b, sim in semantic_pairs:
                ha, hb = self.phash_by_path.get(a), self.phash_by_path.get(b)
                if ha and hb and hamming_distance_hex(ha, hb) <= NEAR_DUP_PHASH:
                    direct_pairs.append((a, b, sim, {"semantic": sim, "phash_direct": True}))
                else:
                    need_verify.append((a, b, sim))
            logger.info(
                "Этап В: %d пар по pHash (без ORB), %d на геометрию",
                len(direct_pairs), len(need_verify),
            )

            # 4. Этап В: геометрическая верификация (ORB + RANSAC + лица)
            self._emit_phase("Этап В: геометрическая верификация…")
            verified_pairs = direct_pairs + self._stage_c_verify(need_verify, config)
            self._pause.wait()
            if self._cancel.is_set():
                # Сохраняем верифицированные пары перед выходом
                self._replace_partial_pairs(verified_pairs)
                return

            # 5. Кластеризация в группы
            groups = self._cluster(verified_pairs, semantic_items, config)
            groups = self._include_exact_in_similar(groups)
            self.similar_groups = groups
            # exact_groups уже посчитаны по SHA-256 выше и от семантики не зависят

            # Финальное сохранение всех найденных групп
            self._partial_save(self.exact_groups, self.similar_groups, final=True)

            self._emit_phase("Готово")
            finish(False)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.exception("duplicate search failed")
            # Иначе UI показывает «Поиск прерван», хотя это был сбой — и
            # пользователь никак не видит, что нужно смотреть лог.
            self._emit_phase("Ошибка поиска — см. photodesk.log")
            self._emit_progress(0, 0, "ошибка индекса")
            finish(True)
        finally:
            self._searching = False
            finish(self._cancel.is_set())

    # --------------------------------------------------------------- Этап А

    # Как часто записывать вычисленные pHash/эмбеддинги (этап А): без этого
    # отмена или сбой заставляли пересчитывать сотни тысяч фото заново.
    PARTIAL_SAVE_INTERVAL = 4.0

    def _compute_exact_groups(
        self, scope: str | None, rebuild: bool = False
    ) -> tuple[list[list[str]], bool]:
        """Точные дубликаты по SHA-256 для всех фото области.

        Хешируются только файлы, у которых есть «близнец» по размеру (это
        необходимое условие побайтовой копии). Уже посчитанные SHA-256 из
        кэша переиспользуются, если size/mtime не изменились. Возвращает
        ``(группы, отменено_ли)``.
        """
        by_size: dict[int, list[tuple[str, int, int]]] = {}
        try:
            for path, size, mtime, _dhash in self.catalog.search_rows(scope):
                by_size.setdefault(int(size), []).append(
                    (path, int(size), int(mtime))
                )
        except Exception:
            logger.warning("exact: не удалось прочитать файлы области", exc_info=True)
            return [], False

        candidates = [
            item
            for group in by_size.values() if len(group) >= 2
            for item in group
        ]
        total = len(candidates)
        self._emit_phase(f"Точные: SHA-256 · {total}")
        self._emit_progress(0, total, "")
        if not candidates:
            return [], False

        cached = {} if rebuild else self.catalog.sha_cache([p for p, _s, _m in candidates])
        entries: list[tuple[str, str]] = []
        todo: list[tuple[str, int, int]] = []
        for path, size, mtime in candidates:
            row = cached.get(path)
            if row and row[0] == size and row[1] == mtime and row[2]:
                entries.append((path, str(row[2])))
            else:
                todo.append((path, size, mtime))

        done = total - len(todo)
        last_emit = time.monotonic()

        def hash_one(item: tuple[str, int, int]):
            if self._cancel.is_set():
                return None
            return sha256_file(item[0])

        if todo:
            workers = 4
            chunk = 64
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for start in range(0, len(todo), chunk):
                    self._pause.wait()
                    if self._cancel.is_set():
                        break
                    part = todo[start:start + chunk]
                    results = list(pool.map(hash_one, part))
                    pending: list[tuple] = []
                    for (path, size, mtime), sha in zip(part, results, strict=False):
                        if self._cancel.is_set():
                            break
                        if sha:
                            entries.append((path, sha))
                            pending.append((path, size, mtime, sha, None, None))
                        done += 1
                    if pending:
                        self.catalog.hash_cache_put_many(pending)
                    now = time.monotonic()
                    if now - last_emit >= 0.5 or start + chunk >= len(todo):
                        last_emit = now
                        self._emit_progress(
                            done, total, os.path.basename(part[-1][0]) if part else ""
                        )
        groups = group_exact(entries)
        groups.sort(key=lambda group: sorted(group)[0])
        cancelled = self._cancel.is_set()
        if not cancelled:
            logger.info("Точные: %d групп из %d кандидатов (%d файлов)", len(groups), total, done)
        return groups, cancelled

    def _include_exact_in_similar(
        self, groups: list[list[str]]
    ) -> list[list[str]]:
        """Показать точные копии и во вкладке «Похожие» (как раньше).

        После SHA-этапа копии могут не иметь embedding (оптимизация
        duplicate_sha256_map), поэтому семантический конвейер их не находит.
        Для каждой точной группы гарантируем 100%-связь и добавляем группу,
        если её ещё нет среди похожих.
        """
        result = [list(g) for g in groups]
        if not self.exact_groups:
            return result
        member_group: dict[str, frozenset[str]] = {}
        for g in result:
            fs = frozenset(g)
            for p in g:
                member_group[p] = fs
        for eg in self.exact_groups:
            if len(eg) < 2:
                continue
            # UI считает сходство группы относительно её первого элемента
            ref = eg[0]
            for other in eg[1:]:
                self.pair_pct[(ref, other)] = 1.0
                self.pair_pct[(other, ref)] = 1.0
            fs = frozenset(eg)
            target = member_group.get(eg[0])
            if target is not None and fs <= target:
                continue
            result.append(list(eg))
            for p in eg:
                member_group[p] = fs
        return result

    def _stage_a_candidates(
        self, items: list[dict], config: SearchConfig
    ) -> set[tuple[str, str]]:
        """Этап А: пары-кандидаты по pHash и временным окнам."""
        candidates: set[tuple[str, str]] = set()

        # pHash пары. На больших библиотеках попарный обход внутри 256 бакетов
        # даёт ~1.6 млрд сравнений в Python и «вешает» этап А на часы —
        # используем тот же ANN, что и на этапе Б, и переиспользуем результат.
        phashes = {r["path"]: r["phash"] for r in items if r["phash"]}
        all_paths = [r["path"] for r in items if r.get("path")]
        phash_pairs: set[tuple[str, str]] = set()
        self._ann_candidates = None
        if len(all_paths) > 5_000:
            # Крупная библиотека: ANN считается здесь и переиспользуется на
            # этапе Б-2. Раньше он запускался только при наличии pHash-,
            # а во внешнем пространстве (DINOv2) отпечатков может не быть —
            # тогда Б-2 уходил в LSH с жёстким лимитом и терял часть пар.
            if phashes:
                tol = IDENTICAL_PHASH_TOLERANCE if config.mode == SEARCH_MODE_IDENTICAL else config.phash_tolerance
                phash_pairs = phash_candidate_pairs_numpy(phashes, tolerance=tol)
                logger.warning(
                    "Большая библиотека: pHash %d пар + ANN-кандидаты",
                    len(phash_pairs),
                )
            from app.config import settings as get_settings
            from app.vector_search import topk_pairs

            cfg = get_settings()
            backend = str(cfg.value("duplicates/search_backend", "hnsw"))
            k = int(str(cfg.value("duplicates/knn_k", DEFAULT_KNN_K)))
            self._emit_progress(0, 100, f"ANN-индекс: {backend}")
            embedding_map = (
                {} if self._lazy_semantic else
                {r["path"]: r["embedding"] for r in items
                 if r.get("embedding") is not None}
            )
            vector_dim = None
            model_version = None
            from app import onnx_embeddings as ml
            if config.embedding_space != "semantic":
                spec = ml.resolve_spec(config.embedding_space)
                if spec is not None:
                    vector_dim = spec.dim
                    try:
                        model_version = ml.model_version(spec=spec)
                    except TypeError:
                        model_version = ml.model_version()
            else:
                model_version = ml.model_version()
            # Кэш ANN-кандидатов: ключ по (пространство, бэкенд, k, dim,
            # версия модели, подпись множества path+mtime). Пока состав
            # векторов не менялся — индекс не перестраивается (finding 2/10).
            cache_key = (
                config.embedding_space, backend, k, vector_dim,
                model_version, _vector_set_signature(items),
            )
            ann_pairs = topk_pairs(
                all_paths,
                self._embedding if self._lazy_semantic else embedding_map.get,
                backend=backend,
                k=k,
                dim=vector_dim,
                cache_key=cache_key,
            )
            self._ann_candidates = ann_pairs
            phash_pairs |= ann_pairs
            candidates |= phash_pairs
            self._emit_progress(len(candidates), 0, f"pHash/ANN: {len(phash_pairs)} пар")
        elif phashes:
            tol = IDENTICAL_PHASH_TOLERANCE if config.mode == SEARCH_MODE_IDENTICAL else config.phash_tolerance
            phash_pairs = phash_candidate_pairs(phashes, tolerance=tol)
            candidates |= phash_pairs

        # Временные окна (burst). На больших библиотеках один тайм-окон может
        # содержать десятки тысяч файлов (нет EXIF → mtime) и дать миллиарды
        # пар; похожие кадры в любом случае найдёт ANN по эмбеддингам.
        timed = [(r["path"], r["exif_dt"] or r["mtime"] or 0) for r in items]
        if len(items) <= 20_000:
            burst_pairs = burst_candidate_pairs(timed, window_s=config.burst_window_s)
        else:
            burst_pairs = set()
        candidates |= burst_pairs
        self._emit_progress(len(candidates), 0, f"+burst: {len(burst_pairs)} пар")

        # раньше pHash-пары пересчитывались здесь заново только ради лога —
        # на сотнях тысяч фото это лишние секунды и память
        logger.info("Этап А: %d пар-кандидатов (pHash=%d, burst=%d)",
                    len(candidates), len(phash_pairs), len(burst_pairs))
        return candidates

    # --------------------------------------------------------------- Этап Б

    def _stage_b_semantic(
        self, items: list[dict], candidate_pairs: set[tuple[str, str]], config: SearchConfig
    ) -> list[tuple[str, str, float]]:
        """Этап Б: семантическое сходство эмбеддингов через косинусное расстояние.

        Возвращает список (path_a, path_b, similarity) для пар выше порога.
        """
        embeddings = (
            {} if self._lazy_semantic
            else {r["path"]: r["embedding"] for r in items if r["embedding"] is not None}
        )
        get_emb = self._embedding if self._lazy_semantic else embeddings.get
        # При 100k+ эмбеддингов порог 0.85 даёт миллиарды «похожих» пар —
        # физически не обходимых. Для больших библиотек используем строгий
        # порог 0.95: остаются реальные варианты одного кадра, а ANN держит
        # полноту >0.98.
        # Порог из ползунка пользователя — без принудительного ужесточения.
        # Пользователь сознательно выбирает мягкий результат и готов ждать,
        # поэтому «защита от большого числа пар» больше не может менять
        # semantics поиска.
        threshold = config.semantic_threshold
        verified: list[tuple[str, str, float]] = []

        pairs = list(candidate_pairs)
        total = len(pairs)
        done = 0
        started = last_emit = time.monotonic()

        for a, b in pairs:
            self._pause.wait()
            if self._cancel.is_set():
                break
            ea = get_emb(a)
            eb = get_emb(b)
            if ea is None or eb is None:
                continue
            sim = cosine_similarity(ea, eb)
            if sim >= threshold:
                verified.append((a, b, sim))
                self.pair_pct[(a, b)] = sim
                self.pair_pct[(b, a)] = sim
            done += 1
            if time.monotonic() - last_emit >= 0.5:
                last_emit = time.monotonic()
                self._emit_progress(done, total, self._progress_text(done, total, started, "семантика"))
                verified = self._limit_verified(verified)
                self._checkpoint(verified, pending=True)

        verified = self._limit_verified(verified)
        self._emit_progress(done, total, f"семантика: {len(verified)} пар")
        logger.info("Этап Б: %d/%d пар прошли семантический порог", len(verified), total)

        # Этап Б-2: семантический фоллбэк для пар с эмбеддингами, не прошедших pHash
        fallback_verified = self._stage_b_fallback_semantic(
            items, candidate_pairs, verified, config, threshold=threshold
        )
        verified.extend(fallback_verified)
        logger.info("Этап Б-2 (fallback): добавлено %d пар", len(fallback_verified))

        return verified

    def _stage_b_fallback_semantic(
        self,
        items: list[dict],
        candidate_pairs: set[tuple[str, str]],
        verified_pairs: list[tuple[str, str, float]],
        config: SearchConfig,
        threshold: float | None = None,
    ) -> list[tuple[str, str, float]]:
        """Фоллбэк: семантическое сравнение для пар с эмбеддингами, не прошедших pHash.

        pHash-бакетинг может терять пары с разными префиксами хешей, даже если
        изображения семантически похожи (например, d(5) vs d(6)). Этап проверяет
        все пары с эмбеддингами, не вошедшие в candidate_pairs, и добавляет
        те, что проходят семантический порог.
        """
        # В БД embedding хранится blob-ом; в items должны быть уже декодированные
        # numpy-вектора. Битые/недекодированные строки просто пропускаем.
        if self._lazy_semantic:
            paths = [r["path"] for r in items]
            get_emb = self._embedding
        else:
            embeddings = {
                r["path"]: r["embedding"]
                for r in items
                if isinstance(r.get("embedding"), np.ndarray) and r["embedding"].ndim == 1
            }
            paths = list(embeddings.keys())
            get_emb = embeddings.get  # type: ignore[assignment]
        if len(paths) < 2:
            return []
        path_set = set(paths)
        # Уже проверенные пары (из этапа А). Считаем только пары, у которых
        # есть эмбеддинги: иначе len(checked) превышает число возможных пар
        # и total становится отрицательным — фоллбэк молча пропускался.
        checked: set[tuple[str, str]] = set()
        for a, b, _ in verified_pairs:
            if a in path_set and b in path_set:
                checked.add((a, b) if a < b else (b, a))
        for a, b in candidate_pairs:
            if a in path_set and b in path_set:
                checked.add((a, b) if a < b else (b, a))

        # Маленькие выборки проверяем полностью (это контракт точности и
        # существующие тесты). Большие — через ANN: O(n²) на 100k+ файлов
        # никогда не завершится, а LSH на случайных проекциях даёт ~0.97 полноты.
        if len(paths) <= MAX_SEMANTIC_FALLBACK:
            todo = [
                (a, b)
                for i, a in enumerate(paths)
                for b in paths[i + 1:]
                if ((a, b) if a < b else (b, a)) not in checked
            ]
        else:

            cached_ann = getattr(self, "_ann_candidates", None)
            if cached_ann is not None:
                # Уже посчитано на этапе А — не тратим минуты на повтор
                candidates = cached_ann
            else:
                candidates = ann_candidates(
                    embeddings if not self._lazy_semantic else None,
                    paths=paths,
                    loader=self._embedding if self._lazy_semantic else None,
                    cancel=self._cancel.is_set,
                    progress=lambda done, total: self._emit_progress(
                        done, total, "ANN: построение индекса"
                    ),
                )
            todo = [p for p in candidates if p not in checked]
            logger.info(
                "Этап Б-2: ANN-кандидатов %d пар из %d эмбеддингов", len(todo), len(paths)
            )

        fallback_verified: list[tuple[str, str, float]] = []
        total = len(todo)
        if total == 0:
            return []

        done = 0
        started = last_emit = time.monotonic()
        self._emit_phase("Этап Б-2: семантический фоллбэк…")
        self._emit_progress(0, total, "построение ANN-индекса")

        for a, b in todo:
            self._pause.wait()
            if self._cancel.is_set():
                break
            ea, eb = get_emb(a), get_emb(b)
            if ea is None or eb is None:
                continue
            sim = cosine_similarity(ea, eb)
            if sim >= (threshold if threshold is not None else config.semantic_threshold):
                fallback_verified.append((a, b, sim))
                self.pair_pct[(a, b)] = sim
                self.pair_pct[(b, a)] = sim
            done += 1
            if time.monotonic() - last_emit >= 0.5:
                last_emit = time.monotonic()
                self._emit_progress(done, total, self._progress_text(done, total, started, "фоллбэк"))
                fallback_verified = self._limit_verified(fallback_verified)
                self._checkpoint(fallback_verified, pending=True)

        logger.info("Этап Б-2 (fallback): добавлено %d пар", len(fallback_verified))
        return fallback_verified

    # --------------------------------------------------------------- Этап В

    # --------------------------------------------------------------- кластеризация

    def _cluster(
        self, verified_pairs: list[tuple[str, str, float, dict]], items: list[dict], config: SearchConfig
    ) -> list[list[str]]:
        """Кластеризация подтверждённых пар; см. duplicates_util.cluster_verified_pairs.

        Сигнатура с items/config сохранена для существующих вызовов, аргументы
        в алгоритме не используются.
        """
        return cluster_verified_pairs(verified_pairs)

    def _is_exact_group(self, group: list[str]) -> bool:
        """Группа считается «точной» если все файлы имеют одинаковый pHash (растекторизация)."""
        if len(group) < 2:
            return False
        first_ph = self.phash_by_path.get(group[0])
        if not first_ph:
            return False
        return all(self.phash_by_path.get(p) == first_ph for p in group)

# --------------------------------------------------------------------------- вспомогательные


def _norm(path: str) -> str:
    from app.paths import _norm as n
    return n(path)


def _like_prefix(path: str) -> str:
    from app.paths import _like_prefix as lp
    return lp(path)


