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
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from itertools import islice

import numpy as np
from PySide6.QtCore import QObject, Signal

from app.ann import ann_candidates
from app.catalog import Catalog
from app.features import FeatureStore
from app.hashindex import format_dhash
from app.hashing import dhash_file
from app.imaging import is_video
from app.perceptual import (
    BURST_WINDOW_S,
    burst_candidate_pairs,
    compute_phash,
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
MAX_GROUP_SIZE = 12
# Сколько пар максимально передавать в этап В (ORB) и хранить в partial-кэше.
DEFAULT_MAX_VERIFY_PAIRS = 550_000
DEFAULT_KNN_K = 30
from app.semantic import (
    EMBEDDING_VERSION,
    FACE_IOU_THRESHOLD,
    MAX_SEMANTIC_SIMILARITY,
    compute_embedding,
    cosine_similarity,
    detect_faces,
    detect_objects,
    embedding_to_blob,
    iou,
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
FACE_PRIORITY_BOOST = 0.05         # бонус к сходству при совпадении лиц
# предел полного перебора пар в семантическом фоллбэке (O(n²)); выше — ANN/LSH
MAX_SEMANTIC_FALLBACK = 3000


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


def _format_eta(seconds: float) -> str:
    if seconds < 60:
        return f"{max(1, int(seconds))} с"
    if seconds < 3600:
        return f"{int(seconds // 60)} мин"
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"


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


class DuplicateSearchController(QObject):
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

    def _embedding(self, path: str):
        """Ленивый доступ к эмбеддингу с маленьким LRU-кэшем."""
        cached = self._emb_cache.get(path)
        if cached is not None:
            self._emb_cache.move_to_end(path)
            return cached
        value = self.catalog.get_embedding(path)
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
            self.similar_groups = groups
            self.exact_groups = [g for g in groups if self._is_exact_group(g)]

            # Финальное сохранение всех найденных групп
            self._partial_save(self.exact_groups, self.similar_groups, final=True)

            self._emit_phase("Готово")
            finish(False)
        except Exception:
            logger.exception("duplicate search failed")
            # Иначе UI показывает «Поиск прерван», хотя это был сбой — и
            # пользователь никак не видит, что нужно смотреть лог.
            self._emit_phase("Ошибка поиска — см. photodesk.log")
            self._emit_progress(0, 0, "ошибка индекса")
            finish(True)
        finally:
            self._searching = False
            finish(self._cancel.is_set())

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

    # --------------------------------------------------------------- Этап А

    # Как часто записывать вычисленные pHash/эмбеддинги (этап А): без этого
    # отмена или сбой заставляли пересчитывать сотни тысяч фото заново.
    PARTIAL_SAVE_INTERVAL = 4.0

    def _load_or_compute_semantic(self, scope: str | None, rebuild: bool = False,
                                  space: str = "semantic") -> list[dict]:
        """Загружает семантические записи из БД, вычисляя отсутствующие.

        Возвращает список {path, phash, embedding, exif_dt, mtime}.
        Вычисление выполняется только для файлов, у которых ещё нет строки
        в photo_semantic, и для записей со старой версией алгоритма
        эмбеддинга (emb_ver ниже текущей) — чтобы не повторять тяжёлые
        cv2/PIL операции при каждом запуске поиска.
        """
        if space != "semantic":
            # Внешнее векторное пространство (DINOv2): эмбеддинги уже
            # посчитаны фоновым индексатором, здесь только читаем их.
            from app import onnx_embeddings as ml

            items = self.catalog.get_space_items(space, ml.model_version(), ml.DIM)
            phashes = {r["path"]: r["phash"] for r in self.catalog.get_all_semantic_paths()}
            for item in items:
                item["phash"] = phashes.get(item["path"])
                item["exif_dt"] = 0.0
            if scope:
                allowed = {r["path"] for r in self.catalog.get_paths_in_scope(scope)}
                items = [i for i in items if i["path"] in allowed]
            self._lazy_semantic = False
            return items

        # Загружаем только пути с phash (без embedding — экономим память).
        # Для ограниченной области — записи, чей путь входит в её поддерево
        # (раньше здесь загружался пустой список и ВСЯ область пересчитывалась
        # заново при каждом поиске).
        existing_rows = (
            self.catalog.get_all_semantic_paths() if scope is None
            else self.catalog.get_semantic_paths_in_scope(scope)
        )
        existing_paths = {r["path"] for r in existing_rows}

        # Если есть новые файлы без семантики — вычисляем
        if scope:
            rows = self.catalog.get_paths_in_scope(scope)
        else:
            rows = self.catalog.get_all_photo_paths()
        all_photo_paths = {r["path"] for r in rows}

        # missing: файлы без строки в photo_semantic + записи со СТАРОЙ
        # версией алгоритма эмбеддинга — после изменения формата (например,
        # исправления бага mask_ratio) старые векторы обязаны пересчитаться.
        stale = {
            r["path"] for r in existing_rows
            if r.get("emb_ver", 0) < EMBEDDING_VERSION
        }
        missing = (all_photo_paths - existing_paths) | (all_photo_paths & stale)

        if missing:
            missing_list = sorted(missing)
            total_missing = len(missing_list)
            self._emit_phase(
                f"Этап А: индексация {total_missing} файлов "
                f"(уже в кэше {len(all_photo_paths) - total_missing})…"
            )
            # dHash нужен только тем файлам, у которых его ещё нет. Раньше
            # для КАЖДОГО файла делался отдельный SELECT в file_hashes —
            # на 900k фото это были лишние 900k запросов.
            need_dhash = (
                set(missing_list) if rebuild
                else self.catalog.paths_missing_dhash() & set(missing_list)
            )
            # Точные копии по SHA-256 не требуют эмбеддинга: они попадут в
            # результат по pHash. Один запрос вместо compute_embedding на файл.
            sha_by_path = self.catalog.duplicate_sha256_map()
            exact_copies = set(sha_by_path)
            phash_by_sha: dict[str, str | None] = {}

            def compute_one(path: str):
                if is_video(path):
                    # cv2/PIL не читают mp4 как изображение: каждая попытка
                    # давала warning в лог и пустые phash/embedding.
                    phash = emb = None
                    try:
                        exif_dt = float(os.path.getmtime(path))
                    except OSError:
                        exif_dt = 0.0
                else:
                    # pHash считается из IMREAD_GRAYSCALE — это контракт
                    # Exact-групп в интеграционных тестах; подмена на BGR→GRAY
                    # меняет отпечатки на 1–2 бита и ломает группировку.
                    sha = sha_by_path.get(path)
                    if sha is not None and sha in phash_by_sha:
                        phash = phash_by_sha[sha]
                    else:
                        phash = compute_phash(path)
                        if sha is not None:
                            phash_by_sha[sha] = phash
                    # Для точных копий embedding не нужен — их находит pHash.
                    # Большие оригиналы читаем уменьшённо: дескриптору всё
                    # равно нужны 128×128, а полный 50 Мп decode во много раз дороже.
                    reduced = False
                    if path not in exact_copies:
                        try:
                            reduced = os.path.getsize(path) > 4_000_000
                        except OSError:
                            pass
                    emb = None if path in exact_copies else compute_embedding(
                        path, reduced=reduced
                    )
                    exif_dt = _exif_dt(path)
                try:
                    mtime = int(os.path.getmtime(path))
                except OSError:
                    mtime = 0
                emb_blob = embedding_to_blob(emb) if emb is not None else None
                row = (path, phash, emb_blob, exif_dt, mtime)
                hash_item = None
                if path in need_dhash and not is_video(path):
                    try:
                        dhashes = dhash_file(path)
                        if dhashes:
                            try:
                                size_int = int(os.path.getsize(path))
                            except OSError:
                                size_int = 0
                            hash_item = (path, size_int, mtime, None, format_dhash(dhashes))
                    except Exception:
                        logger.debug("dhash failed for %s", path, exc_info=True)
                return row, hash_item

            # Число потоков можно поднять на сетевых дисках (там узкое место I/O)
            # переменной PHOTODESK_INDEX_WORKERS без правки кода.
            try:
                workers = max(2, min(64, int(os.environ.get("PHOTODESK_INDEX_WORKERS", "8"))))
            except ValueError:
                workers = max(2, min(8, (os.cpu_count() or 2)))
            window = workers * 3  # ограничить число futures в памяти
            it = iter(missing_list)
            new_rows: list[tuple] = []
            hash_items: list[tuple] = []
            done = 0
            started = last_emit = time.monotonic()
            smoothed_rate = 0.0

            # OpenCV/PIL освобождают GIL, поэтому потоки дают реальный прирост;
            # результаты собираются в одном потоке и пишутся пачками в БД.
            with ThreadPoolExecutor(max_workers=workers) as pool:
                while True:
                    self._pause.wait()
                    if self._cancel.is_set():
                        break
                    chunk = list(islice(it, window))
                    if not chunk:
                        break
                    futures = {pool.submit(compute_one, p): p for p in chunk}
                    for fut in as_completed(futures):
                        if self._cancel.is_set():
                            break
                        path = futures[fut]
                        try:
                            row, hash_item = fut.result()
                        except Exception:
                            logger.debug("semantic index failed for %s", path, exc_info=True)
                            # Всё равно пишем строку: иначе файл останется
                            # в missing и будет пересчитываться вечно.
                            row, hash_item = (path, None, None, 0.0, 0), None
                        new_rows.append(row)
                        if hash_item is not None:
                            hash_items.append(hash_item)
                        done += 1
                    # Пишем пачкой в одном потоке — соединения sqlite остаются
                    # потоко-локальными, гонок и «database is locked» нет.
                    if new_rows:
                        self.catalog.upsert_semantic(new_rows)
                        new_rows = []
                    if hash_items:
                        self.catalog.hash_cache_put_many(hash_items)
                        hash_items = []
                    now = time.monotonic()
                    if now - last_emit >= 1.0:
                        rate = done / max(0.1, now - started)
                        smoothed_rate = rate if smoothed_rate == 0 else (
                            0.8 * smoothed_rate + 0.2 * rate
                        )
                        # На старте первая пачка холодная и даёт бессмысленно
                        # большой ETA (бывало 112 часов). Пока статистики мало,
                        # показываем скорость без прогноза.
                        speed = f"{smoothed_rate:.0f} файл/с"
                        if done < 100 or time.monotonic() - started < 10:
                            text = f"оценка времени… · {speed}"
                        else:
                            eta = _format_eta(
                                (total_missing - done) / max(0.01, smoothed_rate)
                            )
                            text = f"≈{eta} · {speed}"
                        self._emit_progress(done, total_missing, text)
                        last_emit = now

            # Сохраняем остатки ВСЕГДА (даже при отмене), чтобы уже вычисленные
            # pHash/embedding не терялись и не считались заново.
            if new_rows:
                self.catalog.upsert_semantic(new_rows)
            if hash_items:
                self.catalog.hash_cache_put_many(hash_items)
            self._emit_progress(done, total_missing, "индексация завершена")

        # Перезагружаем только область (с embedding — нужно для этапа Б).
        # Раньше здесь читались ВСЕ эмбеддинги библиотеки и лишь затем
        # отфильтровывались — на 200k фото это сотни МБ лишней памяти.
        # Порог по памяти: 20k × 424 × 4 ≈ 34 МБ — выше переходим на ленивую
        # загрузку, чтобы полный поиск по 900k фото не съел ~1.5 ГБ.
        lazy = len(all_photo_paths) > 20_000
        self._lazy_semantic = lazy
        if lazy:
            # LRU на 4096 при 11 млн случайных пар давал почти 100 % промахов:
            # каждый вопрос — новый SQLite connection с ATTACH sim. Держим
            # все эмбеддинги библиотеки в памяти (~1.5 ГБ на 918k), дальше
            # выборки пар идут по dict без диска.
            self._emb_cache_max = max(self._emb_cache_max, len(all_photo_paths) + 1000)
        if lazy:
            rows = (
                self.catalog.get_semantic_paths_in_scope(scope) if scope is not None
                else self.catalog.get_all_semantic_paths()
            )
            return rows
        if scope is not None:
            return self.catalog.get_semantic_in_scope(scope)
        return self.catalog.get_all_semantic()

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
            if config.embedding_space != "semantic":
                from app import onnx_embeddings as ml

                vector_dim = ml.DIM
            ann_pairs = topk_pairs(
                all_paths,
                self._embedding if self._lazy_semantic else embedding_map.get,
                backend=backend,
                k=k,
                dim=vector_dim,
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

    def _stage_c_verify(
        self, semantic_pairs: list[tuple[str, str, float]], config: SearchConfig
    ) -> list[tuple[str, str, float, dict]]:
        """Этап В: геометрическая верификация (ORB + RANSAC) + детекция лиц/объектов.

        Для каждой пары с высоким семантическим сходством:
          1. Обнаруживаем лица (Haar) и объекты (контуры)
          2. Проверяем IoU зон интереса — если лица/объекты не пересекаются, отбрасываем
          3. ORB + RANSAC — подтверждаем геометрическое сходство
          4. Бонус к сходству при совпадении лиц

        Возвращает (path_a, path_b, final_score, meta).
        """
        verified: list[tuple[str, str, float, dict]] = []
        total = len(semantic_pairs)

        def add_boost(score: float, boost: float) -> float:
            # Бонус не должен УМЕНЬШАТЬ уже высокое сходство: раньше
            # min(0.95, 1.0 + 0.05) давало 0.95 для почти идентичных кадров.
            return max(score, min(MAX_SEMANTIC_SIMILARITY, score + boost))

        done = 0
        started = last_emit = time.monotonic()

        # Кэш детекций: path -> (faces, objects)
        detect_cache: dict[str, tuple[list, list]] = {}

        def get_detections(path: str):
            if path not in detect_cache:
                faces = detect_faces(path) if config.use_faces else []
                objects = detect_objects(path) if config.use_objects else []
                detect_cache[path] = (faces, objects)
            return detect_cache[path]

        from app.features import default_features_dir

        store = FeatureStore(default_features_dir(self.catalog, self.thumbs_dir))

        for a, b, sim in semantic_pairs:
            self._pause.wait()
            if self._cancel.is_set():
                break

            meta: dict = {"semantic": sim, "orb_inliers": 0, "face_iou": 0.0, "object_iou": 0.0}
            final_score = sim

            # Детекции
            faces_a, objs_a = get_detections(a)
            faces_b, objs_b = get_detections(b)

            # IoU лиц
            face_iou = 0.0
            if faces_a and faces_b and config.use_faces:
                best_face = 0.0
                for fa in faces_a:
                    for fb in faces_b:
                        best_face = max(best_face, iou(fa, fb))
                face_iou = best_face
                meta["face_iou"] = face_iou
                if face_iou >= config.face_iou_threshold:
                    final_score = add_boost(final_score, FACE_PRIORITY_BOOST)

            # IoU объектов (fallback, если нет лиц)
            obj_iou = 0.0
            if objs_a and objs_b and config.use_objects and face_iou < config.face_iou_threshold:
                best_obj = 0.0
                for oa in objs_a:
                    for ob in objs_b:
                        best_obj = max(best_obj, iou(oa, ob))
                obj_iou = best_obj
                meta["object_iou"] = obj_iou
                if obj_iou >= config.face_iou_threshold:
                    final_score = add_boost(final_score, FACE_PRIORITY_BOOST * 0.5)

            # Если есть лица/объекты, но они не пересекаются — ложное срабатывание
            has_faces_or_objects = bool(faces_a or faces_b or objs_a or objs_b)
            if has_faces_or_objects and face_iou < config.face_iou_threshold and obj_iou < config.face_iou_threshold:
                # Фон похож, но главные объекты разные — отбрасываем
                done += 1
                if time.monotonic() - last_emit >= 0.5:
                    last_emit = time.monotonic()
                    self._emit_progress(
                        done, total, self._progress_text(done, total, started, "отсев ложных")
                    )
                continue

            # ORB + RANSAC верификация
            try:
                if not store.prepare(a, 0, 0) or not store.prepare(b, 0, 0):
                    # Не удалось подготовить признаки — полагаемся на семантику + IoU
                    if final_score >= config.semantic_threshold:
                        verified.append((a, b, final_score, meta))
                        # оценка обязательна: без неё пара не попадёт в
                        # pair_pct, не сохранится в кэш и не будет
                        # фильтроваться ползунком
                        self.pair_pct[(a, b)] = final_score
                        self.pair_pct[(b, a)] = final_score
                    done += 1
                    continue
                inl = store.match_pair(a, b)
                meta["orb_inliers"] = inl
                if inl >= config.orb_min_inliers:
                    verified.append((a, b, final_score, meta))
                    self.pair_pct[(a, b)] = final_score
                    self.pair_pct[(b, a)] = final_score
                elif final_score >= 0.95 and (face_iou >= config.face_iou_threshold or obj_iou >= config.face_iou_threshold):
                    # Очень высокая семантика + совпадение объектов — принимаем без ORB
                    verified.append((a, b, final_score, meta))
                    self.pair_pct[(a, b)] = final_score
                    self.pair_pct[(b, a)] = final_score
            except Exception:
                logger.debug("ORB verification failed for %s, %s", a, b, exc_info=True)
                if final_score >= config.semantic_threshold:
                    verified.append((a, b, final_score, meta))
                    self.pair_pct[(a, b)] = final_score
                    self.pair_pct[(b, a)] = final_score

            done += 1
            if time.monotonic() - last_emit >= 0.5:
                last_emit = time.monotonic()
                self._emit_progress(
                    done, total, self._progress_text(done, total, started, "верификация")
                )
                self._checkpoint(verified)

        self._emit_progress(done, total, f"верифицировано: {len(verified)}")
        logger.info("Этап В: %d/%d пар прошли верификацию", len(verified), total)
        return verified

    # --------------------------------------------------------------- кластеризация

    def _cluster(
        self, verified_pairs: list[tuple[str, str, float, dict]], items: list[dict], config: SearchConfig
    ) -> list[list[str]]:
        """Кластеризация подтверждённых пар в компактные группы.

        Связный компонент разрезается на куски не больше MAX_GROUP_SIZE:
        top-K рёбра легко связывают десятки тысяч фото в один «дубликат».
        Внутри куска сначала идёт эталон, затем соседи по убыванию оценки.
        """
        adj: dict[str, dict[str, float]] = defaultdict(dict)
        for a, b, score, _meta in verified_pairs:
            adj[a][b] = score
            adj[b][a] = score

        groups: list[list[str]] = []
        seen: set[str] = set()

        # Сортируем вершины по степени (количеству связей)
        vertices = sorted(adj.keys(), key=lambda v: len(adj[v]), reverse=True)

        for start in vertices:
            if start in seen:
                continue
            # BFS компонента
            comp: list[str] = []
            stack = [start]
            seen.add(start)
            while stack:
                v = stack.pop()
                comp.append(v)
                for w in adj[v]:
                    if w not in seen:
                        seen.add(w)
                        stack.append(w)

            # Разрезаем компонент на компактные кластеры вокруг эталонов:
            # полный BFS давал бы один «дубликат» на 97 тыс. файлов.
            unassigned = set(comp)
            while unassigned:
                center = max(
                    unassigned,
                    key=lambda v: sum(1 for w in adj[v] if w in unassigned),
                )
                ranked = sorted(
                    (w for w in unassigned if w != center),
                    key=lambda w: adj[center].get(w, 0.0),
                    reverse=True,
                )
                members = [center] + ranked[:MAX_GROUP_SIZE - 1]
                groups.append(members)
                unassigned.difference_update(members)

        # Фильтруем группы с 1 участником (не дубликаты)
        groups = [g for g in groups if len(g) >= 2]
        # Сортируем по размеру группы (по убыванию)
        groups.sort(key=len, reverse=True)
        return groups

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


def _exif_dt(path: str) -> float:
    from app.perceptual import _exif_dt as ed
    return ed(path)
