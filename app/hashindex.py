"""Индекс отпечатков dHash для поиска похожих на большой базе (сотни тысяч фото).

Что здесь решается:
  * хеши хранятся не строками в словаре, а массивом numpy (n × 4 uint64: четыре
    поворота) — 800 тысяч фото занимают около 25 МБ;
  * пары-кандидаты ищутся не перебором всех пар (O(n²)), а через полосы (LSH):
    две картинки с близкими хешами совпадают хотя бы по одной «полосе» бит.
    Для небольших баз (до EXACT_LIMIT фото) используется точный перебор;
  * найденные связи (i, j, расстояние) хранятся и переиспользуются: ползунок
    порога и смена правила эталона перегруппировывают их без нового поиска.

Модуль не зависит от Qt и базы данных.
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left
from collections.abc import Callable, Iterable

import numpy as np

from app.hashing import MAX_EDGES, TooManyMatches, _popcount, similarity_pct

EXACT_LIMIT = 6000      # до стольких фото — полный перебор (точный результат)
TIE_LIMIT = 512         # больше «равных по степени» вершин не отдаём правилу эталона
RECALL = 0.99           # целевая полнота банд-поиска при заданном пороге
MAX_BANDS = 96          # потолок числа полос (время растёт линейно)
WINDOW = 64             # сколько соседей по ключу сравнивать внутри одной корзины
_SEED = 20261028


class Cancelled(Exception):
    """Поиск прерван пользователем."""


# ----------------------------------------------------------------- хеши в массив


def parse_dhashes(values: list) -> tuple[np.ndarray, np.ndarray]:
    """Строки кэша «h0,h1,h2,h3» (по 16 hex-символов) → (массив n×4 uint64, маска «есть хеш»).

    Пустые и повреждённые значения (в том числе '' — отметка «не читается»)
    дают has=False.
    """
    n = len(values)
    H = np.zeros((n, 4), dtype=np.uint64)
    has = np.zeros(n, dtype=bool)
    chunks: list[bytes] = []
    idx: list[int] = []
    for i, v in enumerate(values):
        if v and len(v) == 67:
            try:
                chunks.append(bytes.fromhex(v.replace(",", "")))
            except ValueError:
                continue
            idx.append(i)
    if chunks:
        arr = np.frombuffer(b"".join(chunks), dtype=">u8").reshape(-1, 4)
        H[idx] = arr.astype(np.uint64)
        has[idx] = True
    return H, has


def format_dhash(hashes: list[str]) -> str:
    return ",".join(hashes)


# ------------------------------------------------------------------- снимок базы


class HashSnapshot:
    """Компактный снимок области поиска: пути, размеры, mtime и хеши в массивах.

    Пути отсортированы, поиск пути по индексу — бинарный (без словаря на
    сотни тысяч записей).
    """

    def __init__(self, paths, sizes, mtimes, H, has):
        order = None
        if any(paths[i] > paths[i + 1] for i in range(len(paths) - 1)):
            order = sorted(range(len(paths)), key=paths.__getitem__)
        if order is not None:
            paths = [paths[i] for i in order]
            sizes, mtimes, H, has = sizes[order], mtimes[order], H[order], has[order]
        self.paths: list[str] = paths
        self.sizes: np.ndarray = sizes
        self.mtimes: np.ndarray = mtimes
        self.H: np.ndarray = H
        self.has: np.ndarray = has
        self.alive: np.ndarray = np.ones(len(paths), dtype=bool)  # False — файл удалён

    @classmethod
    def from_rows(cls, rows: Iterable[tuple]) -> HashSnapshot:
        """rows: (path, size, mtime, dhash_строка_или_None)."""
        paths: list[str] = []
        sizes: list[int] = []
        mtimes: list[int] = []
        dh: list = []
        for path, size, mtime, d in rows:
            paths.append(path)
            sizes.append(size)
            mtimes.append(mtime)
            dh.append(d)
        H, has = parse_dhashes(dh)
        return cls(
            paths,
            np.array(sizes, dtype=np.int64),
            np.array(mtimes, dtype=np.int64),
            H,
            has,
        )

    def __len__(self) -> int:
        return len(self.paths)

    def mark_deleted(self, paths: Iterable[str]):
        """Удалённые файлы больше не участвуют в группировке."""
        for p in paths:
            i = self.index_of(p)
            if i is not None:
                self.alive[i] = False

    def photo_dicts(self) -> list[dict]:
        """Словари {path, size, mtime} — для проходов, которым нужен такой вид."""
        return [
            {"path": p, "size": int(s), "mtime": int(m)}
            for p, s, m in zip(self.paths, self.sizes.tolist(), self.mtimes.tolist(), strict=False)
        ]

    def index_of(self, path: str) -> int | None:
        i = bisect_left(self.paths, path)
        if i < len(self.paths) and self.paths[i] == path:
            return i
        return None

    def distance(self, i: int, j: int) -> int | None:
        """Расстояние dHash между двумя фото с учётом поворотов (16 сочетаний)."""
        if not (self.has[i] and self.has[j]):
            return None
        x = self.H[i][:, None] ^ self.H[j][None, :]
        return int(_popcount(np, x).min())

    def distance_paths(self, a: str, b: str) -> int | None:
        i, j = self.index_of(a), self.index_of(b)
        if i is None or j is None:
            return None
        return self.distance(i, j)

    def matches_for(self, hashes: list[str], max_distance: int) -> list[str]:
        """Пути фото, похожих на образец (поиск по образцу): векторно по всей базе."""
        sample = np.array([int(h, 16) for h in hashes], dtype=np.uint64)
        idx = np.flatnonzero(self.has & self.alive)
        out: list[int] = []
        for s in range(0, len(idx), 200_000):
            part = idx[s:s + 200_000]
            x = self.H[part][:, :, None] ^ sample[None, None, :]
            d = _popcount(np, x).reshape(len(part), -1).min(axis=1)
            out.extend(part[d <= max_distance].tolist())
        return [self.paths[i] for i in out]


# ------------------------------------------------------------------ поиск связей


def _empty():
    return (
        np.zeros(0, dtype=np.int32),
        np.zeros(0, dtype=np.int32),
        np.zeros(0, dtype=np.uint8),
    )


def compute_edges(
    H: np.ndarray,
    max_distance: int,
    max_edges: int = MAX_EDGES,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int], None] | None = None,
    exact_limit: int = EXACT_LIMIT,
):
    """Все пары (i < j) с расстоянием dHash ≤ max_distance → массивы (ii, jj, dd).

    H — массив n×4 uint64 (повороты 0/90/180/270). Для n ≤ exact_limit — точный
    перебор. Для больших баз — полосы: для порога ≤ 6 бит (сходство ≥ 90 %) практически
    полный результат, для более мягких порогов возможны пропуски самых слабых пар.
    Бросает TooManyMatches, если пар больше max_edges, и Cancelled при отмене.
    """
    n = len(H)
    if n < 2:
        return _empty()
    if n <= exact_limit:
        return _exact_edges(H, max_distance, max_edges, cancel, progress)
    return _banded_edges(H, max_distance, max_edges, cancel, progress)


def _exact_edges(H, max_distance, max_edges, cancel, progress):
    n = len(H)
    ii: list[np.ndarray] = []
    jj: list[np.ndarray] = []
    dd: list[np.ndarray] = []
    total = 0
    for a in range(n - 1):
        if cancel is not None and a % 64 == 0 and cancel():
            raise Cancelled
        rest = H[a + 1:]
        x = H[a][None, :, None] ^ rest[:, None, :]
        d = _popcount(np, x).reshape(len(rest), -1).min(axis=1)
        hit = np.flatnonzero(d <= max_distance)
        if hit.size:
            ii.append(np.full(hit.size, a, dtype=np.int32))
            jj.append((hit + a + 1).astype(np.int32))
            dd.append(d[hit].astype(np.uint8))
            total += hit.size
            if total > max_edges:
                raise TooManyMatches
        if progress is not None and a % 256 == 0:
            progress(a, n)
    if not ii:
        return _empty()
    return np.concatenate(ii), np.concatenate(jj), np.concatenate(dd)


def _band_masks(bits: int, bands: int) -> list[np.uint64]:
    """Маски полос: непересекающиеся куски случайных перестановок 64 бит."""
    rng = np.random.default_rng(_SEED)
    per_perm = max(1, 64 // bits)
    masks: list[np.uint64] = []
    while len(masks) < bands:
        perm = rng.permutation(64)
        for c in range(per_perm):
            sel = perm[c * bits:(c + 1) * bits]
            m = 0
            for b in sel:
                m |= 1 << int(b)
            masks.append(np.uint64(m))
            if len(masks) == bands:
                break
    return masks


def band_plan(n: int, max_distance: int) -> tuple[int, int]:
    """(бит в полосе, число полос) для базы из n фото и порога max_distance."""
    m = 4 * n
    bits = max(10, min(24, int(round(math.log2(max(m, 2)))) - 2))
    if max_distance <= 0:
        return bits, 1
    p_clean = (1.0 - bits / 64.0) ** max_distance  # шанс, что полоса не задета отличиями
    bands = math.ceil(math.log(1 - RECALL) / math.log(1 - p_clean))
    return bits, max(3, min(MAX_BANDS, bands))


def expected_recall(n: int, max_distance: int) -> float:
    """Ожидаемая полнота банд-поиска для пар на расстоянии ровно max_distance."""
    if n <= EXACT_LIMIT:
        return 1.0
    bits, bands = band_plan(n, max_distance)
    p_clean = (1.0 - bits / 64.0) ** max_distance
    return 1.0 - (1.0 - p_clean) ** bands


def _banded_edges(H, max_distance, max_edges, cancel, progress):
    n = len(H)
    flat = np.ascontiguousarray(H).reshape(-1)  # индекс = фото * 4 + поворот
    bits, bands = band_plan(n, max_distance)
    masks = _band_masks(bits, bands)

    all_i: list[np.ndarray] = []
    all_j: list[np.ndarray] = []
    all_d: list[np.ndarray] = []
    total = 0
    for b, mask in enumerate(masks):
        if cancel is not None and cancel():
            raise Cancelled
        keys = flat & mask
        order = np.argsort(keys)
        ks = keys[order]
        for w in range(1, WINDOW + 1):
            pos = np.flatnonzero(ks[:-w] == ks[w:])
            if pos.size == 0:
                break  # равные ключи идут подряд: больших групп уже нет
            a = order[pos]
            c = order[pos + w]
            pa = a >> 2
            pc = c >> 2
            ok = (pa != pc) & (((a & 3) == 0) | ((c & 3) == 0))
            if not ok.any():
                continue
            a, c, pa, pc = a[ok], c[ok], pa[ok], pc[ok]
            d = _popcount(np, flat[a] ^ flat[c])
            sel = d <= max_distance
            if sel.any():
                all_i.append(np.minimum(pa[sel], pc[sel]).astype(np.int32))
                all_j.append(np.maximum(pa[sel], pc[sel]).astype(np.int32))
                all_d.append(d[sel].astype(np.uint8))
                total += int(sel.sum())
                if total > 4 * max_edges:
                    raise TooManyMatches
        if progress is not None:
            progress(b + 1, bands)

    if not all_i:
        return _empty()
    ii = np.concatenate(all_i)
    jj = np.concatenate(all_j)
    dd = np.concatenate(all_d)
    # одна пара могла найтись в нескольких полосах/поворотах: оставляем наименьшее расстояние
    key = ii.astype(np.int64) * n + jj
    order = np.lexsort((dd, key))
    key = key[order]
    first = np.ones(len(key), dtype=bool)
    first[1:] = key[1:] != key[:-1]
    order = order[first]
    if len(order) > max_edges:
        raise TooManyMatches
    return ii[order], jj[order], dd[order]


# ----------------------------------------------------------- группы вокруг эталона


def cluster_edges(
    n: int,
    edges,
    max_distance: int,
    extra_pairs: Iterable[tuple[int, int, float]] | None = None,
    prefer: Callable[[list[int]], int] | None = None,
) -> list[list[int]]:
    """Группы вокруг эталона («звезда», как в digiKam) по готовым связям.

    edges — (ii, jj, dd) из compute_edges (используются связи с dd ≤ max_distance).
    extra_pairs — (i, j, процент): связи другого происхождения (признаки ORB);
    берутся, если процент не ниже порога. Группа — эталон (первый элемент) + фото,
    напрямую связанные с эталоном, поэтому сходство каждого файла с эталоном не
    ниже порога. Эталон — фото с наибольшим числом связей; среди равных —
    prefer(индексы) -> индекс, если задан.
    Возвращает группы индексов (эталон первым).
    """
    ii, jj, dd = edges
    keep = dd <= max_distance
    adj: dict[int, dict[int, float]] = {}
    pct_table = [similarity_pct(d) for d in range(65)]
    for i, j, d in zip(ii[keep].tolist(), jj[keep].tolist(), dd[keep].tolist(), strict=False):
        pct = pct_table[d]
        adj.setdefault(i, {})[j] = pct
        adj.setdefault(j, {})[i] = pct
    if extra_pairs:
        min_pct = similarity_pct(max_distance)
        for i, j, pct in extra_pairs:
            if i == j or pct + 1e-9 < min_pct:
                continue
            if pct > adj.get(i, {}).get(j, 0.0):
                adj.setdefault(i, {})[j] = pct
                adj.setdefault(j, {})[i] = pct

    groups: list[list[int]] = []
    owner: dict[int, list[int]] = {}
    seen: set[int] = set()
    for start in adj:
        if start in seen:
            continue
        comp = []
        stack = [start]
        seen.add(start)
        while stack:
            v = stack.pop()
            comp.append(v)
            for w in adj[v]:
                if w not in seen:
                    seen.add(w)
                    stack.append(w)

        remaining = set(comp)
        deg = {v: len(adj[v]) for v in comp}
        # Куча «максимальная степень первой». Раньше на каждом шаге
        # перебирались все оставшиеся вершины: на связной компоненте в сотни
        # тысяч фото (реальная база) это квадратичный перебор и поиск
        # фактически зависал. Куча даёт O(E log V), результат тот же:
        # при равной степени выбирается вершина с меньшим индексом.
        heap = [(-deg[v], v, v) for v in comp]
        heapq.heapify(heap)
        while heap:
            neg, _, v = heap[0]
            if v not in remaining or -neg != deg[v]:
                heapq.heappop(heap)  # устаревшая запись
                continue
            top = -neg
            if top <= 0:
                break  # оставшиеся без связей разберёт блок «осиротевших»
            if prefer is None:
                center = v
            else:
                # Правило эталона получает всех «равных по степени». На
                # огромных связных компонентах таких вершин десятки тысяч —
                # собирать их на каждую группу значит снова прийти к O(V²).
                # Для больших ничьих берём меньший индекс (как без правила):
                # на членство в группах это влияет незначительно, а поиск
                # перестаёт зависать.
                tied: list[int] = []
                while heap and -heap[0][0] == top and len(tied) <= TIE_LIMIT:
                    neg2, _, v2 = heapq.heappop(heap)
                    if v2 in remaining and -neg2 == deg[v2]:
                        tied.append(v2)
                if len(tied) > TIE_LIMIT:
                    for v2 in tied:
                        heapq.heappush(heap, (-deg[v2], v2, v2))
                    center = v
                else:
                    tied.sort()
                    center = prefer(tied) if len(tied) > 1 else tied[0]
                    for v2 in tied:
                        if v2 != center:
                            heapq.heappush(heap, (-deg[v2], v2, v2))
            members = sorted(w for w in adj[center] if w in remaining)
            taken = [center] + members
            for v2 in taken:
                remaining.discard(v2)
            for v2 in taken:
                for w in adj[v2]:
                    if w in remaining:
                        deg[w] -= 1
                        heapq.heappush(heap, (-deg[w], w, w))
            group = taken
            groups.append(group)
            for v in group:
                owner[v] = group

        # «осиротевшие»: все их связи уже в других группах — добавляем к
        # группе лучшего соседа (они напрямую связаны с эталоном этой группы),
        # а не собираем чужие вершины в отдельную «группу-сироту».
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
                target = [anchor]
                groups.append(target)
                owner[anchor] = target
                remaining.discard(anchor)
            if target is None:
                continue
            for v in orphans:
                if v in remaining:
                    target.append(v)
                    owner[v] = target
                    remaining.discard(v)
    return groups


from typing import Any


def _min_arr(a, b) -> Any:
    import numpy as np
    return np.minimum(a, b)


def _compute_dist_arr(H, idx, lo, hi):
    import numpy as np
    dists = np.full(len(lo), 64, dtype=np.int64)
    for a in range(4):
        for c in range(4):
            x = np.asarray(H[idx[lo], a] ^ H[idx[hi], c], dtype=np.uint64)
            d = _popcount(np, x).astype(np.int64)
            dists = np.minimum(dists, d)
    return dists


def lsh_edges(
    H: np.ndarray,
    idx: np.ndarray,
    max_distance: int,
    bits: int = 10,
    bands: int = 4,
    max_bucket: int = 200,
):
    """Связи для очень больших баз (аварийный режим, когда полный перебор невозможен).

    Кандидаты — совпадения по полосам битов поворота 0°; расстояние для каждой пары
    считается по всем четырём поворотам. Возвращает (ii, jj, dd) с глобальными
    индексами снимка, как compute_edges. Полнота ниже полной: пары, не совпавшие
    ни в одной полосе, теряются.
    """
    empty = (np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros(0, np.uint8))
    n = len(idx)
    if n < 2:
        return empty
    base = H[idx, 0]
    mask = np.uint64((1 << bits) - 1)
    pairs_lo: list[np.ndarray] = []
    pairs_hi: list[np.ndarray] = []
    for band in range(bands):
        keys = (base >> np.uint64(band * bits)) & mask
        order = np.argsort(keys, kind="stable")
        ks = keys[order]
        bounds = np.flatnonzero(np.diff(ks)) + 1
        starts = np.concatenate(([0], bounds))
        ends = np.concatenate((bounds, [len(ks)]))
        sizes = ends - starts
        for s, e in zip(starts[(sizes >= 2) & (sizes <= max_bucket)], ends[(sizes >= 2) & (sizes <= max_bucket)], strict=False):
            members = order[s:e]
            a, b = np.triu_indices(len(members), 1)
            lo = members[a]
            hi = members[b]
            # дедупликация локальных пар внутри бакета — дешевле на уровне бакета,
            pairs_lo.append(np.minimum(lo, hi))
            pairs_hi.append(np.maximum(lo, hi))
    if not pairs_lo:
        return empty
    lo = np.concatenate(pairs_lo).astype(np.int64)
    hi = np.concatenate(pairs_hi).astype(np.int64)
    uniq = np.unique(lo * n + hi)
    lo = uniq // n
    hi = uniq % n
    # расстояние по всем 16 сочетаниям поворотов — как в _exact_edges
    _dists = _compute_dist_arr(H, idx, lo, hi)

    keep = _dists <= max_distance
    gi = idx[lo[keep]].astype(np.int32)
    gj = idx[hi[keep]].astype(np.int32)
    return gi, gj, _dists[keep].astype(np.uint8)
