"""Алгоритмы хэширования: SHA-256 для точных дубликатов,
разностный хеш (dHash) с поддержкой поворотов для похожих изображений."""

import hashlib
import logging
import os
from collections.abc import Iterable

from PIL import Image

logger = logging.getLogger(__name__)

# dHash сам по себе принимает пары только от 89 % схожести (≤ 7 бит): на замере
# по случайным парам при 84–88 % ложных совпадений в разы больше, и на большой
# базе они забивают группы. Более мягкие совпадения (обрезки, кадрирование)
# приходят только из проверки признаков ORB, а она тоже не опускается ниже 89 %.
SIMILAR_MAX_DISTANCE = 7   # расстояние Хэмминга по умолчанию (≈ 89% схожести)
# Предел ползунка в UI и его значение по умолчанию. С переходом на
# семантический поиск (этап Б) мягкий порог осмыслен: по умолчанию 50 %
# (32 бита), пользователь может сузить вправо до 100 %.
SIMILAR_MAX_THRESHOLD = 32
# Рабочий по умолчанию порог ~81 %: на реальной библиотеке он даёт почти
# идеальные результаты поиска похожих. Ползунок может уйти и до 50 %.
DEFAULT_SIMILAR_THRESHOLD = 12  # similarity_pct(12) == 81.25 %


def sha256_file(path: str, chunk_size: int = 65536) -> str | None:
    """Вычисляет SHA-256 хэш файла."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def block_hash_file(path: str, head_size: int = 65536, tail_size: int = 65536) -> str | None:
    """Быстрый блочный хэш: размер файла + SHA-256 первых/последних блоков.

    Используется для отсева кандидатов в точные дубликаты без полного SHA-256.
    """
    try:
        st = os.stat(path)
        size = st.st_size
        h = hashlib.sha256()
        h.update(str(size).encode())
        with open(path, "rb") as f:
            head = f.read(min(head_size, size))
            h.update(head)
            if size > head_size:
                f.seek(max(0, size - tail_size))
                tail = f.read(tail_size)
                h.update(tail)
        return h.hexdigest()
    except OSError:
        return None


def dhash_file(path: str) -> list[str] | None:
    """Вычисляет dHash для изображения в нескольких ориентациях (0°, 90°, 180°, 270°),
    чтобы находить повернутые копии (например, вверх ногами). Возвращает список хэшей.
    """
    try:
        hashes = []
        with Image.open(path) as img:
            # JPEG декодируется сразу в уменьшенном виде (масштаб DCT): в разы
            # быстрее для больших фото; для хеша 9×8 детали не нужны
            try:
                img.draft("L", (128, 128))
            except Exception:
                logger.debug("swallowed exception", exc_info=True)
                pass
            img_rgb = img.convert("L")
            
            def compute(im):
                resized = im.resize((9, 8), Image.Resampling.LANCZOS)
                pixels = list(resized.tobytes())  # mode L: байт на пиксель (то же, что getdata)
                diff = []
                for row in range(8):
                    for col in range(8):
                        idx = row * 9 + col
                        diff.append(pixels[idx] > pixels[idx + 1])
                val = 0
                for b in diff:
                    val = (val << 1) | int(b)
                return f"{val:016x}"

            # Базовый (0°)
            hashes.append(compute(img_rgb))
            
            # Повороты на 90, 180, 270 градусов
            for angle in (90, 180, 270):
                rotated = img_rgb.rotate(angle, expand=True)
                hashes.append(compute(rotated))
                
        return hashes
    except Exception:
        logger.debug("swallowed exception", exc_info=True)
        return None


def hamming(h1: str, h2: str) -> int:
    """Расстояние Хэмминга между двумя шестнадцатеричными строками хэшей."""
    try:
        v1 = int(h1, 16)
        v2 = int(h2, 16)
        return bin(v1 ^ v2).count("1")
    except ValueError:
        return 64


def min_hamming(hashes1: list[str], hashes2: list[str]) -> int:
    """Находит минимальное расстояние Хэмминга среди всех возможных поворотов двух списков хэшей."""
    min_dist = 64
    for h1 in hashes1:
        for h2 in hashes2:
            dist = hamming(h1, h2)
            if dist < min_dist:
                min_dist = dist
    return min_dist


def group_exact(entries: list[tuple[str, str]]) -> list[list[str]]:
    """Группировка точных дубликатов по SHA-256."""
    by_hash: dict[str, list[str]] = {}
    for path, sha in entries:
        by_hash.setdefault(sha, []).append(path)
    return [g for g in by_hash.values() if len(g) >= 2]


MAX_EDGES = 2_000_000  # предел числа связей: при мягком пороге на большой базе их слишком много


class TooManyMatches(Exception):
    """Порог похожести слишком мягкий: пар больше, чем можно разумно показать."""



def _popcount(np, x):
    """Число единичных бит в каждом элементе массива uint64."""
    if hasattr(np, "bitwise_count"):  # numpy >= 2.0
        return np.bitwise_count(x)
    table = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
    return table[x.view(np.uint8)].reshape(x.shape + (8,)).sum(axis=-1)


def _dhash_edges(
    parsed: list[list[int]], max_distance: int, max_edges: int = MAX_EDGES
) -> list[tuple[int, int, int]]:
    """Пары (i, j, расстояние) с расстоянием dHash ≤ max_distance (с учётом поворотов)."""
    valid = [i for i, hs in enumerate(parsed) if hs]
    if len(valid) < 2:
        return []
    edges: list[tuple[int, int, int]] = []
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]

    if np is None:  # запасной путь без numpy — медленнее, но работает
        for a, i in enumerate(valid):
            hi = parsed[i]
            for j in valid[a + 1:]:
                d = 64
                for x in hi:
                    for y in parsed[j]:
                        c = (x ^ y).bit_count()
                        if c < d:
                            d = c
                if d <= max_distance:
                    edges.append((i, j, d))
                    if len(edges) > max_edges:
                        raise TooManyMatches
        return edges

    k = max(len(parsed[i]) for i in valid)
    arr = np.array(
        [(parsed[i] + [parsed[i][0]] * k)[:k] for i in valid], dtype=np.uint64
    )
    # Батчирование по «хвосту», чтобы не строить тензор (m, k, k) целиком
    # для всей оставшейся базы разом — пиковая память O(batch * k * k).
    BATCH = 512
    for a in range(len(valid) - 1):
        rest_all = arr[a + 1:]
        for s in range(0, len(rest_all), BATCH):
            rest = rest_all[s:s + BATCH]
            x = arr[a][None, :, None] ^ rest[:, None, :]  # (m, k, k): все повороты
            d = _popcount(np, x).reshape(len(rest), -1).min(axis=1)
            for h in np.nonzero(d <= max_distance)[0]:
                edges.append((valid[a], valid[a + 1 + s + int(h)], int(d[h])))
            if len(edges) > max_edges:
                raise TooManyMatches
    return edges


def cluster_similar(
    entries: list[tuple[str, list[str]]],
    max_distance: int = SIMILAR_MAX_DISTANCE,
    extra_pairs: "Iterable[tuple[str, str, float]] | None" = None,
    prefer=None,
) -> list[list[str]]:
    """Группы похожих изображений вокруг эталона («звезда», как в digiKam).

    Связь между фото возникает, если расстояние dHash (с учётом поворотов) не
    больше max_distance, либо если пара есть в extra_pairs (сопоставление
    признаков ORB, для кадрированных копий) и её сходство в % не ниже порога.

    Каждая группа — эталон + фото, напрямую связанные с эталоном. Эталон —
    первый элемент группы. Поэтому сходство любого файла с эталоном не ниже
    порога, и цепочки A~B~C без A~C в одну группу не склеиваются. В эталоны
    выбирается фото с наибольшим числом связей; среди равных — по правилу
    prefer(список путей) -> путь (если задано).
    """
    n = len(entries)
    if n < 2:
        return []

    parsed: list[list[int]] = []
    for _path, hashes in entries:
        try:
            parsed.append([int(h, 16) for h in hashes] if hashes else [])
        except ValueError:
            parsed.append([])

    adj: list[dict[int, float]] = [dict() for _ in range(n)]
    for i, j, d in _dhash_edges(parsed, max_distance):
        pct = similarity_pct(d)
        adj[i][j] = adj[j][i] = pct
    if extra_pairs:
        min_pct = similarity_pct(max_distance)
        index = {entries[i][0]: i for i in range(n)}
        for path_a, path_b, pct in extra_pairs:
            if pct + 1e-9 < min_pct:
                continue  # слабее порога ползунка — не показываем
            ia, ja = index.get(path_a), index.get(path_b)
            if ia is None or ja is None or ia == ja:
                continue
            if pct > adj[ia].get(ja, 0.0):
                adj[ia][ja] = adj[ja][ia] = pct

    # компоненты связности — только чтобы работать с небольшими кусками
    seen = [False] * n
    groups: list[list[str]] = []
    owner: dict[int, list[str]] = {}
    for start in range(n):
        if seen[start] or not adj[start]:
            continue
        comp = []
        stack = [start]
        seen[start] = True
        while stack:
            v = stack.pop()
            comp.append(v)
            for w in adj[v]:
                if not seen[w]:
                    seen[w] = True
                    stack.append(w)

        remaining = set(comp)
        deg = {v: len(adj[v]) for v in comp}
        while True:
            live = [v for v in remaining if deg[v] > 0]
            if not live:
                break
            top = max(deg[v] for v in live)
            tied = sorted(v for v in live if deg[v] == top)
            center = tied[0]
            if prefer is not None and len(tied) > 1:
                by_path = {entries[v][0]: v for v in tied}
                chosen = by_path.get(prefer([entries[v][0] for v in tied]))
                if chosen is not None:
                    center = chosen
            members = sorted(w for w in adj[center] if w in remaining)
            taken = [center] + members
            for v in taken:
                remaining.discard(v)
            for v in taken:
                for w in adj[v]:
                    if w in remaining:
                        deg[w] -= 1
            group = [entries[v][0] for v in taken]
            groups.append(group)
            for v in taken:
                owner[v] = group

        # «осиротевшие»: добавляем к группе лучшего соседа, а не в отдельную
        # группу из вершин, которые могут быть вовсе не связаны между собой.
        best: dict[int, int] = {}
        for v in sorted(remaining):
            if adj[v]:
                best[v] = max(adj[v], key=lambda w: adj[v][w])
        by_anchor: dict[int, list[int]] = {}
        for v, anchor in best.items():
            by_anchor.setdefault(anchor, []).append(v)
        for anchor, orphans in by_anchor.items():
            target = owner.get(anchor)
            if target is None and anchor in remaining:
                target = [entries[anchor][0]]
                groups.append(target)
                owner[anchor] = target
                remaining.discard(anchor)
            if target is None:
                continue
            for v in orphans:
                if v in remaining:
                    target.append(entries[v][0])
                    owner[v] = target
                    remaining.discard(v)
    return groups


def group_similar(
    entries: list[tuple[str, list[str]]],
    max_distance: int = SIMILAR_MAX_DISTANCE,
    extra_pairs: "Iterable[tuple[str, str, float]] | None" = None,
    prefer=None,
) -> list[list[str]]:
    """Совместимое имя: то же, что cluster_similar."""
    return cluster_similar(entries, max_distance, extra_pairs, prefer)


def band_widths(max_dist: int) -> tuple[int, ...]:
    if max_dist <= 0:
        return (64,)
    if max_dist <= 5:
        return (11, 11, 11, 11, 10, 10)
    if max_dist <= 8:
        return (8, 8, 8, 8, 8, 8, 8, 8, 8)
    return (max_dist,)


def similarity_pct(distance: int) -> float:
    return max(0.0, (1.0 - distance / 64.0) * 100.0)
