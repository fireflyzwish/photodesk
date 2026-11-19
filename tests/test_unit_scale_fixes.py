"""Unit-тесты исправлений под большие библиотеки: раскладка fetchMore,
суммы поддеревьев, близнецы по размеру для хеширования, граница пути."""

import os

from app.catalog import Catalog
from app.duplicates_controller import _is_within
from app.models import PhotoListModel


def _photo(folder, name, size=100, mtime=1000):
    return {"path": os.path.join(folder, name), "folder": folder, "name": name, "size": size, "mtime": mtime}


def test_fetch_more_layout_matches_full_build():
    model = PhotoListModel("/tmp/unused_thumbs")
    model._page_size = 7
    folders = ["/lib/a", "/lib/b", "/lib/c"]
    photos = [_photo(folders[i // 10], f"p{i:03d}.jpg") for i in range(25)]
    sections = {0: {"path": folders[0], "name": "a", "count": 10},
                7: {"path": folders[0] + "x", "name": "ax", "count": 1},
                10: {"path": folders[1], "name": "b", "count": 10},
                20: {"path": folders[2], "name": "c", "count": 5},
                30: {"path": "/lib/late", "name": "late", "count": 0}}
    model.setPhotos(photos)
    model.setSections(sections)
    while model.canFetchMore():
        model.fetchMore()
    full = model._build_layout(model._photos, model._sections)
    assert model._layout == full
    # _photo_row_by_path удалён: эквивалентная проверка через _find_row
    for row, (kind, *rest) in enumerate(full):
        if kind == "photo":
            idx = rest[0]
            assert model._find_row(photos[idx]["path"]) == row


def test_subfolder_counts_sums_whole_subtree(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    root = str(tmp_path / "r")
    layout = {
        root: 0,
        os.path.join(root, "a"): 1,
        os.path.join(root, "a", "b"): 2,
        os.path.join(root, "a", "b", "c"): 3,
        os.path.join(root, "x"): 5,
    }
    cat.replace_root_scan(root, layout)
    photos = []
    for folder, n in layout.items():
        for k in range(n):
            photos.append(_photo(folder, f"f{k}.jpg"))
    cat.upsert_photos(photos)
    got = {d["name"]: d["count"] for d in cat.subfolder_counts(root)}
    assert got == {"a": 6, "x": 5}


def test_hash_twins_only_for_shared_sizes(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    cat.upsert_photos([
        _photo(folder, "a.jpg", size=500),
        _photo(folder, "b.jpg", size=500),
        _photo(folder, "c.jpg", size=900),
    ])
    rows = {r["path"]: r for r in cat.hash_queue(0, 10)}
    assert rows[os.path.join(folder, "a.jpg")]["need_sha"] is True
    assert rows[os.path.join(folder, "b.jpg")]["need_sha"] is True
    assert rows[os.path.join(folder, "c.jpg")]["need_sha"] is False


def test_is_within_respects_path_boundary():
    assert _is_within("/photos/2020", "/photos/2020")
    assert _is_within("/photos/2020/jan", "/photos/2020")
    assert not _is_within("/photos/20200", "/photos/2020")


def test_cluster_edges_chain_has_no_duplicate_vertices():
    import numpy as np
    from app.hashindex import cluster_edges

    # цепочка 0—1—2—3: у 3 все соседи уже в чужой группе
    edges = (
        np.array([0, 1, 2], dtype=np.int32),
        np.array([1, 2, 3], dtype=np.int32),
        np.array([2, 2, 2], dtype=np.uint8),
    )
    groups = cluster_edges(4, edges, 7)
    flat = [v for g in groups for v in g]
    assert len(flat) == len(set(flat)), f"вершина попала в две группы: {groups}"
    assert set(flat) == {0, 1, 2, 3}


def test_cluster_similar_chain_has_no_duplicate_paths():
    from app.hashing import cluster_similar

    # расстояния 0—3—15—63: по 2 бита между соседями
    entries = [("a", ["0" * 16]), ("b", [f"{3:016x}"]), ("c", [f"{15:016x}"]), ("d", [f"{63:016x}"])]
    groups = cluster_similar(entries, 7)
    flat = [p for g in groups for p in g]
    assert len(flat) == len(set(flat)), f"путь попал в две группы: {groups}"
    assert set(flat) == {"a", "b", "c", "d"}


def test_index_of_path_finds_photo_beyond_loaded_page():
    model = PhotoListModel("/tmp/unused_thumbs")
    model._page_size = 2
    photos = [_photo("/lib", f"p{i}.jpg") for i in range(5)]
    model.setPhotos(photos)
    assert model.photoCount() == 2  # загружена только первая страница
    assert model.indexOfPath("/lib/p4.jpg") == 4
    assert model.indexOfPath("/lib/missing.jpg") == -1


def test_keep_pixmaps_updates_memory_counter():
    model = PhotoListModel("/tmp/unused_thumbs")
    model.setPhotos([_photo("/lib", f"p{i}.jpg") for i in range(3)])
    # имитируем кэш: один файл останется, второй исчезнет из новой ленты
    model._pixmaps["/lib/p0.jpg"] = (object(), 1234)
    model._pixmaps["/lib/p9.jpg"] = (object(), 4321)
    model._current_memory_bytes = 5555

    model.setPhotos([_photo("/lib", "p0.jpg"), _photo("/lib", "p1.jpg")], keep_pixmaps=True)

    assert "/lib/p9.jpg" not in model._pixmaps
    assert model._current_memory_bytes == 1234



def test_cluster_edges_long_chain_is_not_quadratic():
    """Цепочка — худший случай для старого перебора «все оставшиеся» на шаг.

    На реальной базе связная компонента бывает в сотни тысяч фото: старый
    алгоритм фактически зависал, поэтому здесь проверяем, что 20 000 вершин
    группируются за разумное время.
    """
    import time

    import numpy as np
    from app.hashindex import cluster_edges

    n = 20000
    ii = np.arange(n - 1, dtype=np.int32)
    jj = np.arange(1, n, dtype=np.int32)
    dd = np.full(n - 1, 2, dtype=np.uint8)
    t0 = time.monotonic()
    groups = cluster_edges(n, (ii, jj, dd), 7)
    elapsed = time.monotonic() - t0
    assert elapsed < 10, f"слишком медленно: {elapsed:.1f}s"
    flat = [v for g in groups for v in g]
    assert len(flat) == len(set(flat))
    assert set(flat) == set(range(n))


def test_cluster_edges_prefer_chooses_among_tied_degrees():
    import numpy as np
    from app.hashindex import cluster_edges

    # две независимые пары: у всех степень 1, правило должно выбрать эталон
    edges = (
        np.array([0, 1], dtype=np.int32),
        np.array([2, 3], dtype=np.int32),
        np.array([2, 2], dtype=np.uint8),
    )
    groups = cluster_edges(4, edges, 7, prefer=lambda tied: tied[-1])
    assert groups == [[2, 0], [3, 1]]


def test_cluster_edges_many_ties_do_not_hang():
    """Больше TIE_LIMIT равных вершин: правило не вызывается, группы не теряются."""
    import numpy as np
    from app.hashindex import cluster_edges

    pairs = 600  # 1200 вершин степени 1 — больше TIE_LIMIT
    ii = np.arange(0, pairs * 2, 2, dtype=np.int32)
    jj = ii + 1
    dd = np.full(pairs, 2, dtype=np.uint8)
    calls = []
    groups = cluster_edges(
        pairs * 2, (ii, jj, dd), 7, prefer=lambda tied: calls.append(len(tied)) or tied[0]
    )
    flat = [v for g in groups for v in g]
    assert len(flat) == len(set(flat))
    assert set(flat) == set(range(pairs * 2))
    assert not any(n > 512 for n in calls)
