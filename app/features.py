"""Второй проход поиска похожих: сопоставление локальных признаков (ORB + RANSAC).

dHash сравнивает изображение целиком и не переживает кадрирование, зум и смещение.
Здесь для каждого фото считаются ключевые точки ORB; пары-кандидаты (отобранные
дешёвой цветовой гистограммой, чтобы не сравнивать всё со всем) проверяются
сопоставлением точек и RANSAC-оценкой подобия (сдвиг + поворот + масштаб).
Если достаточно точек согласованы с одним преобразованием, фото считаются
копиями одного кадра — даже когда одно из них обрезано.

Зависимости: opencv-python-headless и numpy. Без них HAVE_CV2 = False,
и приложение просто работает как раньше (только dHash).
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

CV2_ERROR = ""  # причина, если OpenCV/numpy не импортировались (показывается в UI)
try:
    import cv2
    import numpy as np
    HAVE_CV2 = True
except Exception as exc:  # ImportError, а также несовместимость сборок numpy/opencv
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]
    HAVE_CV2 = False
    CV2_ERROR = f"{type(exc).__name__}: {exc}"

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

# --- параметры (при необходимости подстраиваются) ---------------------------
ANALYZE_SIZE = 640      # длинная сторона картинки для ORB, px
HIST_SIZE = 128         # длинная сторона для цветовой гистограммы, px
ORB_FEATURES = 800      # максимум ключевых точек на фото
RATIO = 0.75            # тест отношения Лоу для сопоставления точек
MIN_GOOD = 12           # минимум «хороших» совпадений до RANSAC
MIN_INLIERS = 15        # минимум точек, согласованных с преобразованием
MIN_INLIER_RATIO = 0.35 # доля согласованных среди хороших совпадений
RANSAC_THRESH = 4.0     # допуск по положению точки, px (в масштабе ANALYZE_SIZE)
SCALE_RANGE = (0.2, 5.0)  # допустимый масштаб между кадрами
HIST_MIN = 0.55         # минимальный коэффициент Бхаттачарьи для кандидатов
NEIGHBORS = 12          # сколько ближайших по цвету кандидатов проверять на фото
_CACHE_VERSION = 1

# Кэш признаков может разрастаться неограниченно: один .npz на каждую версию
# файла. Держим его в разумных рамках (уборка идёт в фоне после старта).
# Лимит по умолчанию: 50 ГБ — с запасом над текущим размером (~29 ГБ),
# чтобы уборка не удаляла свежие признаки при нормальной работе.
# При необходимости можно уменьшить через настройки (если будет добавлено).
FEATURES_MAX_BYTES = 50 * 1024 ** 3   # 50 ГБ
FEATURES_MAX_AGE_DAYS = 180

ProgressFn = Callable[[int, int, str], None]


def feature_pct(inliers: int) -> float:
    """Шкала похожести пары по числу совпавших точек (логарифмическая, 60–100 %).

    Линейная шкала насыщалась: 100 совпавших точек и 700 давали одинаковые 100 %.
    Логарифм разводит значения: 15 точек ≈ 66 %, 100 ≈ 84 %, 700 ≈ 100 %.
    """
    import math
    return 60.0 + 40.0 * min(1.0, math.log1p(inliers) / math.log1p(700))


def _load_gray_and_hist(path: str):
    with Image.open(path) as img:
        try:
            img.draft("RGB", (ANALYZE_SIZE * 2, ANALYZE_SIZE * 2))
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        rgb = ImageOps.exif_transpose(img).convert("RGB")
    rgb.thumbnail((ANALYZE_SIZE, ANALYZE_SIZE), Image.Resampling.LANCZOS)
    gray = np.asarray(rgb.convert("L"))

    small = rgb.copy()
    small.thumbnail((HIST_SIZE, HIST_SIZE))
    arr = np.asarray(small, dtype=np.uint8) >> 5  # 3 бита на канал → 512 корзин
    idx = (
        (arr[..., 0].astype(np.int32) << 6)
        | (arr[..., 1].astype(np.int32) << 3)
        | arr[..., 2].astype(np.int32)
    )
    hist = np.bincount(idx.ravel(), minlength=512).astype(np.float32)
    hist /= max(float(hist.sum()), 1.0)
    return gray, np.sqrt(hist)  # sqrt: скалярное произведение = коэф. Бхаттачарьи


def extract(path: str):
    """→ (keypoints Nx2 float32, descriptors Nx32 uint8, sqrt-гистограмма) или None."""
    try:
        gray, hist = _load_gray_and_hist(path)
        orb = cv2.ORB_create(nfeatures=ORB_FEATURES)  # type: ignore[attr-defined]
        kps, des = orb.detectAndCompute(gray, None)
    except Exception:
        logger.debug("swallowed exception", exc_info=True)
        return None
    if des is None or len(kps) == 0:
        return (
            np.zeros((0, 2), np.float32),
            np.zeros((0, 32), np.uint8),
            hist,
        )
    pts = np.array([k.pt for k in kps], dtype=np.float32)
    return pts, des, hist


def default_features_dir(catalog, thumbs_dir: str = "") -> str:
    """Каталог кэша признаков.

    Живёт рядом с similarity.db (отдельное хранилище кеша), а не в корне
    данных — так библиотека и кэш не смешиваются. Для совместимости с
    объектами без similarity_path используется старый путь рядом с thumbs.
    """
    sim_path = getattr(catalog, "similarity_path", "") if catalog is not None else ""
    if sim_path:
        return os.path.join(os.path.dirname(os.path.normpath(sim_path)), "features")
    if thumbs_dir:
        return os.path.join(os.path.dirname(os.path.normpath(thumbs_dir)), "features")
    return os.path.join(os.path.expanduser("~"), ".photodesk", "features")


def relocate_feature_cache(old_dir: str, new_dir: str) -> bool:
    """Перенести старый каталог признаков на новое место (однократно).

    В пределах одной файловой системы это мгновенный rename, а не копирование
    десятков гигабайт. Если новый каталог уже существует или старый пуст,
    ничего не делаем.
    """
    old, new = os.path.normpath(old_dir), os.path.normpath(new_dir)
    if old == new or not os.path.isdir(old):
        return False
    if os.path.isdir(new):
        return False
    try:
        os.makedirs(os.path.dirname(new), exist_ok=True)
        os.rename(old, new)
        logger.info("Кэш признаков перенесён: %s → %s", old, new)
        return True
    except OSError:
        logger.warning("Не удалось перенести кэш признаков %s → %s", old, new, exc_info=True)
        return False


def prune_feature_cache(
    cache_dir: str,
    max_bytes: int = FEATURES_MAX_BYTES,
    max_age_days: int = FEATURES_MAX_AGE_DAYS,
) -> tuple[int, int]:
    """Удалить устаревшие/лишние .npz признаки. → (файлов, байт).

    Сначала удаляются самые старые файлы, пока размер кэша не уложится в
    лимит; дополнительно вычищаются записи старше TTL. Битый/недописанный
    мусор (не .npz) не трогаем.
    """
    if not os.path.isdir(cache_dir):
        return (0, 0)
    entries: list[tuple[float, int, str]] = []
    for dirpath, _dirnames, filenames in os.walk(cache_dir):
        for name in filenames:
            if not name.endswith(".npz"):
                continue
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
                entries.append((st.st_mtime, st.st_size, path))
            except OSError:
                continue

    entries.sort(key=lambda item: item[0])
    total = sum(size for _mtime, size, _path in entries)
    cutoff = time.time() - max_age_days * 86400
    removed = freed = 0
    for mtime, size, path in entries:
        if total <= max_bytes and mtime >= cutoff:
            break
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1
        freed += size
    if removed:
        _remove_empty_shards(cache_dir)
        logger.info(
            "Кэш признаков: удалено %d файлов (%.2f ГБ), осталось %.2f ГБ",
            removed, freed / 1024 ** 3, total / 1024 ** 3,
        )
    return (removed, freed)


def _remove_empty_shards(cache_dir: str) -> None:
    """Удалить пустые подпапки шардов (корень кэша не трогаем)."""
    try:
        with os.scandir(cache_dir) as it:
            shard_dirs = [e.path for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for shard in shard_dirs:
        try:
            if not os.listdir(shard):
                os.rmdir(shard)
        except OSError:
            pass


def _legacy_cache_name(path: str, size: int, mtime: int) -> str:
    """Старое имя файла кэша (sha1 от version|path|size|mtime)."""
    key = f"{_CACHE_VERSION}|{os.path.normcase(path)}|{int(size)}|{int(mtime)}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest() + ".npz"


def _path_cache_hash(path: str) -> str:
    """Хеш пути: общий префикс всех версий признаков одного файла."""
    key = f"{_CACHE_VERSION}|{os.path.normcase(path)}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def feature_cache_file(cache_dir: str, path: str, size: int, mtime: int) -> str:
    """Текущее имя файла кэша для (path, size, mtime).

    Формат ``<шард>/<hash_пути>_<hash_версии>.npz`` позволяет удалять все
    версии признаков одного пути по общему префиксу, не сканируя весь кэш:
    при удалении/перемещении фото читается только один шард (256 подпапок).
    """
    path_hash = _path_cache_hash(path)
    version = hashlib.sha1(f"{int(size)}|{int(mtime)}".encode()).hexdigest()[:16]
    return os.path.join(cache_dir, path_hash[:2], f"{path_hash}_{version}.npz")


def _parse_feature_entries(entries):
    for raw in entries or []:
        if isinstance(raw, dict):
            path = raw.get("path")
            size = raw.get("size")
            mtime = raw.get("mtime")
        elif isinstance(raw, (tuple, list)):
            if len(raw) >= 3:
                path, size, mtime = raw[0], raw[1], raw[2]
            elif len(raw) == 2:
                path, size, mtime = raw[0], raw[1], None
            elif len(raw) == 1:
                path, size, mtime = raw[0], None, None
            else:
                continue
        else:
            path, size, mtime = raw, None, None
        if not path:
            continue
        yield str(path), (int(size) if size is not None else None), (
            int(mtime) if mtime is not None else None
        )


def remove_feature_cache_for_path(
    cache_dir: str, path: str, size: int | None = None, mtime: int | None = None
) -> tuple[int, int]:
    """Удалить все признаки одного пути (включая старые версии). → (файлов, байт)."""
    return remove_feature_cache_entries(cache_dir, [(path, size, mtime)])


def remove_feature_cache_entries(cache_dir: str, entries) -> tuple[int, int]:
    """Удалить кэш признаков для набора удалённых/перемещённых фото.

    Новые файлы удаляются по префиксу хеша пути (все версии файла), а для
    старых кэшей дополнительно проверяется legacy-имя по size/mtime.
    """
    if not cache_dir or not entries or not os.path.isdir(cache_dir):
        return (0, 0)
    prefixes: set[str] = set()
    legacy_names: set[str] = set()
    for path, size, mtime in _parse_feature_entries(entries):
        prefixes.add(_path_cache_hash(path))
        if size is not None and mtime is not None:
            legacy_names.add(_legacy_cache_name(path, size, mtime))
    if not prefixes and not legacy_names:
        return (0, 0)

    candidates: list[str] = []
    # Шардированные новые файлы: один scandir на каждый затронутый шард.
    for shard in sorted({prefix[:2] for prefix in prefixes}):
        shard_dir = os.path.join(cache_dir, shard)
        if not os.path.isdir(shard_dir):
            continue
        try:
            with os.scandir(shard_dir) as it:
                for entry in it:
                    if not entry.is_file() or not entry.name.endswith(".npz"):
                        continue
                    head, _, _rest = entry.name.partition("_")
                    if head in prefixes:
                        candidates.append(entry.path)
        except OSError:
            continue
    # Старый плоский формат: имя вычисляется напрямую, скан не нужен.
    for name in legacy_names:
        fn = os.path.join(cache_dir, name)
        if os.path.isfile(fn):
            candidates.append(fn)

    removed = freed = 0
    for fn in candidates:
        try:
            size = os.path.getsize(fn)
            os.remove(fn)
        except OSError:
            continue
        removed += 1
        freed += size
    if removed:
        _remove_empty_shards(cache_dir)
        logger.info(
            "Кэш признаков: удалено %d файлов (%.1f МБ) для %d путей",
            removed, freed / 1024 ** 2, len(prefixes),
        )
    return (removed, freed)


def clear_feature_cache(cache_dir: str) -> tuple[int, int]:
    """Полностью очистить кэш ORB-признаков. → (файлов, байт).

    Удаляются только файлы кэша (``*.npz`` и недописанные ``*.tmp``);
    посторонние файлы в каталоге не трогаем.
    """
    if not cache_dir or not os.path.isdir(cache_dir):
        return (0, 0)
    removed = freed = 0
    for dirpath, _dirnames, filenames in os.walk(cache_dir):
        for name in filenames:
            is_cache = name.endswith(".npz") or (
                ".npz." in name and name.endswith(".tmp")
            )
            if not is_cache:
                continue
            path = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(path)
                os.remove(path)
            except OSError:
                continue
            removed += 1
            freed += size
    if removed:
        _remove_empty_shards(cache_dir)
        logger.info(
            "Кэш признаков очищен: удалено %d файлов (%.2f ГБ)",
            removed, freed / 1024 ** 3,
        )
    return (removed, freed)


class FeatureStore:
    """Дисковый кэш признаков (npz на фото) + гистограммы в памяти."""

    def __init__(self, cache_dir: str, lru_size: int = 256):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.hists: dict[str, np.ndarray] = {}
        self._files: dict[str, str] = {}
        self._lru: OrderedDict[str, tuple] = OrderedDict()
        self._lru_size = lru_size
        # prepare() идёт из пула потоков: словари и LRU меняем только под замком
        # (сами чтение/запись файлов и вычисления — вне замка)
        self._lock = threading.RLock()

    def _file_for(self, path: str, size: int, mtime: int) -> str:
        return feature_cache_file(self.cache_dir, path, size, mtime)

    def prepare(self, path: str, size: int, mtime: int, force: bool = False) -> bool:
        """Гарантирует наличие признаков на диске; True, если фото пригодно."""
        fn = self._file_for(path, size, mtime)
        if not force and not os.path.exists(fn):
            # Совместимость с кэшем старого формата имени.
            legacy = os.path.join(
                self.cache_dir, _legacy_cache_name(path, size, mtime)
            )
            if os.path.exists(legacy):
                fn = legacy
        with self._lock:
            self._files[path] = fn
        if not force and os.path.exists(fn):
            try:
                with np.load(fn) as z:
                    hist = z["hist"]
                with self._lock:
                    self.hists[path] = hist
                return True
            except Exception:
                logger.debug("swallowed exception", exc_info=True)
                pass  # битый кэш — пересчитаем
        data = extract(path)
        if data is None:
            with self._lock:
                self._files.pop(path, None)
            return False
        pts, des, hist = data
        # уникальное имя: prepare может идти из нескольких потоков для одной
        # и той же картинки (пары проверяются параллельно) — общий .tmp
        # приводил бы к повреждённому npz
        tmp = f"{fn}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            os.makedirs(os.path.dirname(fn), exist_ok=True)
            with open(tmp, "wb") as f:
                np.savez(f, pts=pts, des=des, hist=hist)
            os.replace(tmp, fn)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        with self._lock:
            self.hists[path] = hist
            # свежие данные сразу кладём в LRU, чтобы не читать их с диска
            self._remember(path, (pts, des))
        return True

    def _remember(self, path: str, value: tuple):
        with self._lock:
            self._lru[path] = value
            self._lru.move_to_end(path)
            while len(self._lru) > self._lru_size:
                self._lru.popitem(last=False)

    def get(self, path: str):
        with self._lock:
            hit = self._lru.get(path)
            if hit is not None:
                self._lru.move_to_end(path)
                return hit
            fn = self._files.get(path)
        if not fn:
            return None
        try:
            with np.load(fn) as z:
                value = (z["pts"], z["des"])
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            return None
        self._remember(path, value)
        return value

    def remove(self, path: str, size: int | None = None, mtime: int | None = None) -> tuple[int, int]:
        """Забыть признаки пути и сразу удалить его файлы кэша с диска."""
        with self._lock:
            self.hists.pop(path, None)
            self._files.pop(path, None)
            self._lru.pop(path, None)
        return remove_feature_cache_for_path(self.cache_dir, path, size, mtime)

    def clear(self) -> tuple[int, int]:
        """Очистить кэш признаков полностью (диск + память)."""
        with self._lock:
            self.hists.clear()
            self._files.clear()
            self._lru.clear()
        return clear_feature_cache(self.cache_dir)

    # --- отбор кандидатов -----------------------------------------------
    def candidate_pairs(
        self, paths: list[str], k: int = NEIGHBORS, min_sim: float = HIST_MIN,
        chunk: int = 512,
    ) -> list[tuple[str, str]]:
        paths = [p for p in paths if p in self.hists]
        n = len(paths)
        if n < 2:
            return []
        hist = np.stack([self.hists[p] for p in paths]).astype(np.float32)
        kk = min(k, n - 1)
        pairs: set[tuple[int, int]] = set()
        for s in range(0, n, chunk):
            sim = hist[s:s + chunk] @ hist.T
            rows = np.arange(sim.shape[0])
            sim[rows, s + rows] = -1.0  # сам с собой не сравниваем
            top = np.argpartition(-sim, kk - 1, axis=1)[:, :kk]
            for r in range(sim.shape[0]):
                i = s + r
                for j in top[r]:
                    if sim[r, j] >= min_sim:
                        pairs.add((i, int(j)) if i < j else (int(j), i))
        return [(paths[i], paths[j]) for i, j in sorted(pairs)]

    # --- проверка пары --------------------------------------------------
    def match_pair(self, a: str, b: str) -> int:
        """Число согласованных ключевых точек (0 — пара не подтверждена)."""
        fa, fb = self.get(a), self.get(b)
        if fa is None or fb is None:
            return 0
        (p1, d1), (p2, d2) = fa, fb
        if len(d1) < MIN_GOOD or len(d2) < MIN_GOOD:
            return 0
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        good = []
        for pair in matcher.knnMatch(d1, d2, k=2):
            if len(pair) == 2 and pair[0].distance < RATIO * pair[1].distance:
                good.append(pair[0])
        if len(good) < MIN_GOOD:
            return 0
        src = p1[[m.queryIdx for m in good]].reshape(-1, 1, 2)
        dst = p2[[m.trainIdx for m in good]].reshape(-1, 1, 2)
        m_aff, mask = cv2.estimateAffinePartial2D(
            src, dst, method=cv2.RANSAC,
            ransacReprojThreshold=RANSAC_THRESH, maxIters=2000, confidence=0.99,
        )
        if m_aff is None or mask is None:
            return 0
        scale = float((m_aff[0, 0] ** 2 + m_aff[1, 0] ** 2) ** 0.5)
        if not (SCALE_RANGE[0] <= scale <= SCALE_RANGE[1]):
            return 0
        inliers = int(mask.sum())
        if inliers < MIN_INLIERS or inliers / len(good) < MIN_INLIER_RATIO:
            return 0
        return inliers


def compute_pairs(
    store: FeatureStore,
    photos: list[dict],
    is_cancelled: Callable[[], bool],
    on_phase: Callable[[str], None],
    on_progress: ProgressFn,
    force: bool = False,
) -> tuple[list[tuple[str, str, int]], bool]:
    """Полный проход: признаки → кандидаты → подтверждённые пары.

    Возвращает ([(путь_a, путь_b, число_согласованных_точек)], отменено_ли).
    """
    total = len(photos)
    on_phase(f"Признаки: анализ изображений · {total}")
    workers = max(1, min(4, (os.cpu_count() or 2) - 1))
    done = 0
    ready: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for start in range(0, total, 32):
            if is_cancelled():
                return [], True
            batch = photos[start:start + 32]
            results = list(ex.map(
                lambda p: store.prepare(p["path"], p["size"], p["mtime"], force),
                batch,
            ))
            for p, ok in zip(batch, results, strict=False):
                if ok:
                    ready.append(p["path"])
            done += len(batch)
            on_progress(done, total, os.path.basename(batch[-1]["path"]))

    candidates = store.candidate_pairs(ready)
    on_phase(f"Признаки: сопоставление · {len(candidates)}")
    found: list[tuple[str, str, int]] = []
    for n, (a, b) in enumerate(candidates, 1):
        if is_cancelled():
            return found, True
        inl = store.match_pair(a, b)
        if inl:
            found.append((a, b, inl))
        if n % 20 == 0 or n == len(candidates):
            on_progress(n, len(candidates), os.path.basename(b))
    return found, False
