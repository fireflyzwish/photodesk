"""Семантические эмбеддинги и детекция зон интереса для поиска дубликатов.

Без тяжелых зависимостей (PyTorch/Transformers) используется компактный
дескриптор на базе OpenCV + NumPy:
  * HSV-гистограмма (распределение цветов)
  * LBP-текстура (локальные бинарные шаблоны)
  * Градиентная структура (HOG-подобная)
  * Композиция (расположение основных масс через контуры)

Также встроена детекция лиц через Haar-каскады OpenCV (входят в opencv-python).
Результаты кэшируются в БД (см. duplicate_search.repo) для мгновенного
повторного поиска.
"""

from __future__ import annotations

import logging
import threading

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# Размер эмбеддинга: 128 HSV + 256 LBP (8 соседей → 0..255) + 32 градиент + 8 композиции = 424
EMBEDDING_DIM = 424
# Версия алгоритма эмбеддинга. При изменении формата/логики вычисления
# увеличивается на 1: записи photo_semantic с emb_ver ниже текущей
# автоматически пересчитываются при следующем поиске (миграция v6).
EMBEDDING_VERSION = 2
# Порог косинусного сходства для семантических кандидатов (> 0.85)
SEMANTIC_THRESHOLD = 0.85
# Максимально допустимое сходство для разных файлов (защита от 100% ложных совпадений).
# Идентичные по содержимому файлы должны совпадать по dHash/SHA-256, а не по семантике.
MAX_SEMANTIC_SIMILARITY = 0.95
# Порог IoU для зон интереса: если у пары есть совпадение по лицам/объектам
FACE_IOU_THRESHOLD = 0.30
# Минимальная доля не-фоновой маски, чтобы изображение считалось информативным
MIN_INFORMATIVE_MASK_RATIO = 0.02


# --------------------------------------------------------------------------- Haar лица

_face_cascade: cv2.CascadeClassifier | None = None
_cascade_lock = threading.Lock()


def _get_face_cascade() -> cv2.CascadeClassifier:
    global _face_cascade
    if _face_cascade is None:
        with _cascade_lock:
            if _face_cascade is None:
                cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
                _face_cascade = cv2.CascadeClassifier(cascade_path)
    return _face_cascade


def detect_faces(path: str, max_size: int = 640) -> list[tuple[int, int, int, int]]:
    """Возвращает список bounding box лиц [(x, y, w, h), ...] или пустой список."""
    try:
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is None:
            return []
        h, w = img.shape[:2]
        scale = max_size / max(h, w) if max(h, w) > max_size else 1.0
        if scale < 1.0:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        cascade = _get_face_cascade()
        faces = cascade.detectMultiScale(
            img,
            scaleFactor=1.1,
            minNeighbors=5,
            minSize=(30, 30),
            flags=cv2.CASCADE_SCALE_IMAGE,
        )
        result: list[tuple[int, int, int, int]] = []
        for x, y, fw, fh in faces.tolist():
            # Масштабируем обратно к оригиналу
            result.append(
                (int(x / scale), int(y / scale), int(fw / scale), int(fh / scale))
            )
        return result
    except Exception:
        logger.debug("face detection failed", exc_info=True)
        return []


def detect_objects(path: str, max_size: int = 640) -> list[tuple[int, int, int, int]]:
    """Детекция основных объектов через контуры на бинаризованном градиенте.

    Возвращает bbox значимых объектов (не фон). Используется как fallback,
    когда Haar-каскад не нашёл лиц.
    """
    try:
        img = cv2.imread(path)
        if img is None:
            return []
        h, w = img.shape[:2]
        scale = max_size / max(h, w) if max(h, w) > max_size else 1.0
        if scale < 1.0:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        edges = cv2.Canny(blurred, 50, 150)
        dilated = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
        contours, _ = cv2.findContours(
            dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )

        boxes: list[tuple[int, int, int, int]] = []
        min_area = (w * h) * 0.02  # объекты >= 2% площади
        for cnt in contours:
            x, y, cw, ch = cv2.boundingRect(cnt)
            area = cw * ch
            if area < min_area:
                continue
            # Отбрасываем слишком широкие/высокие (вероятно фон)
            if cw > w * 0.9 or ch > h * 0.9:
                continue
            result = (int(x / scale), int(y / scale), int(cw / scale), int(ch / scale))
            boxes.append(result)
        return boxes[:20]  # ограничиваем количество
    except Exception:
        logger.debug("object detection failed", exc_info=True)
        return []


def iou(box_a: tuple[int, int, int, int], box_b: tuple[int, int, int, int]) -> float:
    """Коэффициент пересечения над объединением для двух bbox."""
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    x1 = max(ax, bx)
    y1 = max(ay, by)
    x2 = min(ax + aw, bx + bw)
    y2 = min(ay + ah, by + bh)
    inter_w = max(0, x2 - x1)
    inter_h = max(0, y2 - y1)
    inter = inter_w * inter_h
    union = aw * ah + bw * bh - inter
    if union <= 0:
        return 0.0
    return inter / union


# --------------------------------------------------------------------------- Эмбеддинг

def _lbp(gray: np.ndarray, radius: int = 1, neighbors: int = 8) -> np.ndarray:
    """Упрощённый LBP: сравнение центрального пикселя с соседями на окружности."""
    h, w = gray.shape
    lbp = np.zeros((h, w), dtype=np.uint8)
    for i in range(neighbors):
        angle = 2 * np.pi * i / neighbors
        x = round(radius * np.cos(angle))
        y = round(-radius * np.sin(angle))
        # Сдвиг изображения
        M = np.float32([[1, 0, x], [0, 1, y]])
        shifted = cv2.warpAffine(gray, M, (w, h), borderMode=cv2.BORDER_REPLICATE)
        lbp = np.bitwise_or(lbp, (shifted >= gray).astype(np.uint8) << i)
    return lbp


def _l2_normalize(vec: np.ndarray, eps: float = 1e-8) -> np.ndarray:
    """L2-нормализовать вектор, защищаясь от нулевой нормы."""
    norm = np.linalg.norm(vec)
    if norm > eps:
        return vec / (norm + eps)
    return vec


def compute_embedding(path: str, img=None, reduced: bool = False) -> np.ndarray | None:
    """Возвращает нормализованный вектор семантических признаков (EMBEDDING_DIM,).

    Компоненты:
      1. HSV-гистограмма (128 корзин) — цветовое распределение
      2. LBP-гистограмма (256 корзин) — текстура
      3. Градиентная гистограмма (32 корзины) — форма/контуры
      4. Композиция (8 значений) — положение масс в квадрантах/полосах

    Каждый компонент нормализуется отдельно перед конкатенацией, чтобы
    один компонент (например, композиция со значениями до 3.0) не доминировал
    над остальными после итоговой L2-нормализации всего вектора.

    Если изображение не загрузилось, пустое или неинформативное (вектор почти нулевой),
    возвращает None — такие файлы исключаются из семантического поиска.
    """
    try:
        # Вызывающая сторона может передать уже декодированное изображение —
        # тогда imread не вызывается повторно (этап А индексации дубликатов).
        if img is None:
            # Для больших оригиналов дескриптору нужны 128×128 пикселей —
            # декодировать 50 Мп впустую расточительно. IMREAD_REDUCED_* читает
            # сразу уменьшенное изображение (на 8 Мп файлах ~4× быстрее).
            flags = cv2.IMREAD_REDUCED_COLOR_8 if reduced else cv2.IMREAD_COLOR
            img = cv2.imread(path, flags)
        if img is None:
            logger.warning("compute_embedding: не удалось прочитать изображение %s", path)
            return None
        h, w = img.shape[:2]
        if h == 0 or w == 0:
            logger.warning("compute_embedding: пустое изображение %s", path)
            return None

        # Единый размер для дескриптора
        small = cv2.resize(img, (128, 128), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        # 1. HSV-гистограмма: H(8) × S(8) × V(2) = 128
        hist_hsv = cv2.calcHist([hsv], [0, 1, 2], None, [8, 8, 2], [0, 180, 0, 256, 0, 256])
        hist_hsv = _l2_normalize(hist_hsv.flatten())  # 128

        # 2. LBP текстура
        lbp = _lbp(gray)
        hist_lbp = np.bincount(lbp.ravel(), minlength=64).astype(np.float32)
        hist_lbp = hist_lbp / (hist_lbp.sum() + 1e-7)  # L1 → сумма = 1
        hist_lbp = _l2_normalize(hist_lbp)  # 64

        # 3. Градиентная структура (Sobel)
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        mag = cv2.magnitude(gx, gy)
        ang = cv2.phase(gx, gy, angleInDegrees=True)
        hist_grad = np.histogram(ang.ravel(), bins=32, range=(0, 360), weights=mag.ravel())[0]
        hist_grad = hist_grad.astype(np.float32)
        hist_grad = hist_grad / (hist_grad.sum() + 1e-7)  # L1 → сумма = 1
        hist_grad = _l2_normalize(hist_grad)  # 32

        # 4. Композиция: центр масс изображения в 4 квадранта + 4 полосы
        mask = (gray > gray.mean()).astype(np.float32)
        total = mask.sum()
        # Доля считается по уменьшенной копии (gray 128×128), а НЕ по оригиналу:
        # деление на пиксели оригинала давало ~0.002 для любой фотографии
        # (мегапиксели делили маску 16384 пикселей) и отбраковывало все
        # реальные изображения как «пустые».
        gh, gw = gray.shape
        mask_ratio = float(total) / float(gh * gw)
        if total > 0:
            yy, xx = np.mgrid[0:gh, 0:gw]
            cx = (xx * mask).sum() / total
            cy = (yy * mask).sum() / total
            # Значения 1.0/2.0/3.0 нормируем к [0, 1], чтобы не доминировали над гистограммами
            cx_zone = (cx / gw - 1.0 / 3.0) / (1.0 / 3.0) if cx < gw * 0.66 else 1.0
            cx_zone = max(0.0, min(1.0, cx_zone))
            cy_zone = (cy / gh - 1.0 / 3.0) / (1.0 / 3.0) if cy < gh * 0.66 else 1.0
            cy_zone = max(0.0, min(1.0, cy_zone))
            comp = np.array([
                cx_zone,
                cy_zone,
                mask[: gh // 2, :].sum() / total,
                mask[gh // 2 :, :].sum() / total,
                mask[:, : gw // 2].sum() / total,
                mask[:, gw // 2 :].sum() / total,
                mask[: gh // 2, : gw // 2].sum() / total,
                mask[gh // 2 :, gw // 2 :].sum() / total,
            ], dtype=np.float32)
        else:
            comp = np.zeros(8, dtype=np.float32)
        comp = _l2_normalize(comp)  # 8

        # Защита от почти пустых/однородных изображений: если неинформативная маска слишком мала,
        # вектор будет близок к нулевому и даст ложные 100% совпадения.
        if mask_ratio < MIN_INFORMATIVE_MASK_RATIO:
            logger.warning(
                "compute_embedding: изображение %s почти пустое/однородное (mask_ratio=%.3f), "
                "исключаем из семантического поиска",
                path, mask_ratio,
            )
            return None

        # Конкатенируем уже нормализованные компоненты, затем итоговая L2-нормализация
        embedding = np.concatenate([hist_hsv, hist_lbp, hist_grad, comp])
        norm = np.linalg.norm(embedding)
        eps = 1e-8
        if norm > eps:
            embedding = embedding / (norm + eps)
        else:
            # Все компоненты нулевые — изображение неинформативно
            logger.warning("compute_embedding: нулевой вектор для %s", path)
            return None
        return embedding.astype(np.float32)
    except Exception:
        logger.exception("compute_embedding failed for %s", path)
        return None


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Косинусное сходство между двумя векторами в диапазоне [0.0, 1.0].

    Оба вектора должны быть предварительно L2-нормализованы (как в
    compute_embedding). Скалярное произведение нормализованных векторов даёт
    косинус угла между ними в [-1, 1]. Поскольку все компоненты эмбеддинга
    неотрицательны (гистограммы и доли композиции), результат лежит в [0, 1],
    где 0.0 — ортогональные (абсолютно разные) векторы, 1.0 — идентичные.
    """
    try:
        a = np.asarray(a, dtype=np.float64)
        b = np.asarray(b, dtype=np.float64)
        eps = 1e-8
        norm_a = np.linalg.norm(a) + eps
        norm_b = np.linalg.norm(b) + eps
        a_n = a / norm_a
        b_n = b / norm_b
        sim = float(np.dot(a_n, b_n))
        # Clamp в [0, 1] — отрицательные значения невозможны для неотрицательных
        # компонентов, но float-погрешности могут дать небольшое отрицательное
        return max(0.0, min(1.0, sim))
    except Exception:
        logger.debug("cosine_similarity failed", exc_info=True)
        return 0.0


def embedding_to_blob(emb: np.ndarray) -> bytes:
    return emb.astype(np.float32).tobytes()


def blob_to_embedding(blob: bytes) -> np.ndarray | None:
    try:
        return np.frombuffer(blob, dtype=np.float32).copy()
    except Exception:
        return None
