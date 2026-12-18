"""ANN-кандидаты для этапа Б поиска дубликатов."""

import itertools
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from app.ann import ann_candidates
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])


def test_topk_handles_missing_embeddings():
    """NULL/короткие эмбеддинги не должны ронять поиск."""
    from app.vector_search import topk_pairs

    rng = np.random.default_rng(31)
    good = (rng.normal(size=424)).astype(np.float32)
    good /= np.linalg.norm(good)
    paths = [f"p{i:03d}" for i in range(40)]

    def loader(p):
        if p == "p000":
            return None
        if p == "p001":
            return np.zeros(1, dtype=np.float32)
        return good + rng.normal(scale=0.05, size=424)

    pairs = topk_pairs(paths, loader, backend="lsh", k=4)
    assert pairs


def test_topk_backends_find_neighbours():
    """HNSW/FAISS/LSH возвращают пары ближайших векторов."""
    from app.vector_search import available_backends, topk_pairs

    rng = np.random.default_rng(21)
    base = rng.normal(size=424).astype(np.float32)
    paths, vectors = [], []
    for i in range(80):
        v = (base + rng.normal(scale=0.05, size=424)).astype(np.float32)
        v /= np.linalg.norm(v)
        paths.append(f"p{i:03d}")
        vectors.append(v)
    lookup = dict(zip(paths, vectors, strict=False))

    for backend in available_backends():
        pairs = topk_pairs(paths, lambda p: lookup[p], backend=backend, k=8)
        assert pairs, f"{backend} не нашёл соседей"


def test_ann_recovers_similar_cluster():
    """Похожие векторы должны попадать в кандидаты с высокой полнотой."""
    rng = np.random.default_rng(7)
    base_a = rng.normal(size=424)
    base_b = rng.normal(size=424)
    embeddings: dict[str, np.ndarray] = {}
    for prefix, base in (("a", base_a), ("b", base_b)):
        for i in range(120):
            v = base + rng.normal(scale=0.05, size=424)
            embeddings[f"{prefix}{i}"] = (v / np.linalg.norm(v)).astype(np.float32)

    pairs = ann_candidates(embeddings)
    a_pairs = {
        p for p in pairs if p[0].startswith("a") and p[1].startswith("a")
    }
    true_a = set(itertools.combinations(sorted(k for k in embeddings if k.startswith("a")), 2))
    recall = len(a_pairs) / len(true_a)
    assert recall >= 0.9, f"полнота ANN {recall:.2f}"


def test_ann_works_with_lazy_loader(tmp_path):
    """Большие базы не держат вектора в памяти — ANN читает их по запросу."""
    import numpy as np
    from app.catalog import Catalog
    from app.semantic import embedding_to_blob

    cat = Catalog(tmp_path / "c.db")
    rng = np.random.default_rng(5)
    base = rng.normal(size=424).astype(np.float32)
    vectors = {}
    for i in range(60):
        v = (base + rng.normal(scale=0.05, size=424)).astype(np.float32)
        v /= np.linalg.norm(v)
        path = f"/p/{i:03d}.jpg"
        vectors[path] = v
        cat.upsert_semantic([(
            path, "abcd", embedding_to_blob(v), None, 1,
        )])

    calls = 0

    def loader(path):
        nonlocal calls
        calls += 1
        return cat.get_embedding(path)

    ann_candidates(paths=list(vectors), loader=loader, bands=24, bits=6)
    assert calls > 0
    # каждый путь запрашивается не более одного раза на этапе кодирования
    assert calls <= len(vectors)


def test_large_library_keeps_user_threshold(tmp_path):
    """Порог пользователя больше не поднимается принудительно."""
    import numpy as np
    from app.catalog import Catalog
    from app.duplicate_search import DuplicateSearchController, SearchConfig

    ctrl = DuplicateSearchController(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    ctrl._lazy_semantic = True
    items = [
        {"path": f"/p/{i}.jpg", "embedding": np.ones(424, dtype=np.float32) * i,
         "phash": "abcd"}
        for i in range(3)
    ]
    result = ctrl._stage_b_semantic(items, set(), SearchConfig(semantic_threshold=0.85))
    assert result == []


def test_ann_reports_progress_and_keeps_partial_on_cancel():
    """Отмена во время ANN не должна превращать результат в ноль."""
    rng = np.random.default_rng(9)
    base = rng.normal(size=424).astype(np.float32)
    embeddings = {}
    for i in range(120):
        v = (base + rng.normal(scale=0.05, size=424)).astype(np.float32)
        v /= np.linalg.norm(v)
        embeddings[f"p{i:03d}"] = v

    bands_seen: list[int] = []

    def progress(done, total):
        bands_seen.append(done)

    full = ann_candidates(embeddings, progress=progress)
    assert full and len(bands_seen) == 16

    state = {"bands": 0}

    def cancel_after_two():
        return state["bands"] >= 2

    def counting(done, total):
        state["bands"] = done

    partial = ann_candidates(
        embeddings, cancel=cancel_after_two, progress=counting
    )
    assert partial, "при отмене после 2 полос должны остаться найденные пары"


def test_large_stage_a_uses_ann_instead_of_pHash_buckets(tmp_path, monkeypatch, caplog):
    """Этап А на 900k хешей не должен делать миллиарды сравнений в Python."""
    import logging

    from app.catalog import Catalog
    from app.duplicate_search import DuplicateSearchController, SearchConfig

    ctrl = DuplicateSearchController(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    ctrl._lazy_semantic = True
    items = [
        {"path": f"/p/{i}.jpg", "phash": "abcdef0123456789", "embedding": None,
         "exif_dt": 0.0, "mtime": 1}
        for i in range(6000)
    ]
    monkeypatch.setattr(
        "app.duplicate_search.ann_candidates", lambda *a, **k: {("/p/1.jpg", "/p/2.jpg")}
    )
    with caplog.at_level(logging.WARNING, logger="app.duplicate_search"):
        pairs = ctrl._stage_a_candidates(items, SearchConfig())
    assert ("/p/1.jpg", "/p/2.jpg") in pairs
    assert "pHash" in caplog.text and "ANN" in caplog.text


def test_find_button_force_restarts_search(tmp_path, monkeypatch):
    """Повторный клик «Найти» запускает поиск, а не показывает старый кэш."""
    from app.catalog import Catalog
    from app.views.duplicates import DuplicatesPage

    page = DuplicatesPage(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    started: list[bool] = []
    monkeypatch.setattr(
        page, "_start_new_search", lambda rebuild=False: started.append(rebuild)
    )
    monkeypatch.setattr(page, "_load_cached_results", lambda **kwargs: True)
    page._start_search()
    assert started == []  # кэш использован
    page._start_search(force=True)
    assert started == [False]  # явный клик запустил поиск заново


def test_cluster_splits_giant_connected_component(tmp_path):
    """Цепочка из 50 похожих фото не должна стать одной группой."""
    from app.catalog import Catalog
    from app.duplicate_search import DuplicateSearchController, SearchConfig

    ctrl = DuplicateSearchController(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    pairs = [(f"p{i:03d}", f"p{i+1:03d}", 0.95, {}) for i in range(49)]
    groups = ctrl._cluster(pairs, [], SearchConfig())
    assert len(groups) > 1
    assert max(len(g) for g in groups) <= 12
    assert sum(len(g) for g in groups) == 50


def test_rescued_cache_without_scores_is_hidden(tmp_path, monkeypatch):
    """Группа без реальной оценки не показывается: ползунок обещает 83+ %."""
    from app.catalog import Catalog
    from app.views.duplicates import DuplicatesPage

    page = DuplicatesPage(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    a, b = "/a.jpg", "/b.jpg"
    page._info = {a: {"path": a}, b: {"path": b}}
    page._cache_scores = {}
    page._new_ctrl = None
    monkeypatch.setattr(page, "_cluster", lambda: [[a, b]])
    page._recluster()
    assert page.similar_groups == []


def test_pair_pct_never_reads_files_from_gui_thread(tmp_path, monkeypatch):
    """Процент сходства берётся из памяти, без dHash с диска."""
    from types import SimpleNamespace

    from app.catalog import Catalog
    from app.views.duplicates import DuplicatesPage

    page = DuplicatesPage(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    page._new_ctrl = SimpleNamespace(
        pair_pct={("/a.jpg", "/b.jpg"): 0.93},
        phash_by_path={"/a.jpg": "ab", "/b.jpg": "ab"},
    )
    monkeypatch.setattr(
        "app.views.duplicates.dhash_file",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("disk read")),
    )
    assert page._pair_pct("/a.jpg", "/b.jpg") == 93.0


def test_verify_pair_limit_warns_once(tmp_path, caplog):
    """Лимит не должен заспамить лог каждые полсекунды."""
    import logging

    from app.catalog import Catalog
    from app.config import settings
    from app.duplicate_search import DuplicateSearchController

    settings().setValue("duplicates/max_verify_pairs", 3)
    ctrl = DuplicateSearchController(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    pairs = [(f"a{i}", f"b{i}", float(i)) for i in range(10)]
    with caplog.at_level(logging.WARNING, logger="app.duplicate_search"):
        for _ in range(5):
            ctrl._limit_verified(pairs)
    assert sum("результат частичный" in r.message for r in caplog.records) == 1


def test_verify_pair_limit_trims_results(tmp_path):
    """Лимит пар удерживает partial-кэш и время этапа В в разумных пределах."""
    from app.catalog import Catalog
    from app.config import settings
    from app.duplicate_search import DuplicateSearchController

    settings().setValue("duplicates/max_verify_pairs", 3)
    ctrl = DuplicateSearchController(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    pairs = [(f"a{i}", f"b{i}", float(i)) for i in range(10)]
    ctrl.pair_pct = {(a, b): s for a, b, s in pairs}
    limited = ctrl._limit_verified(pairs)
    assert len(limited) == 3
    assert [p[2] for p in limited] == [9.0, 8.0, 7.0]
    assert len(ctrl.pair_pct) == 3


def test_keys_dispatch_in_all_modes(tmp_path, monkeypatch):
    """Del/Left/Right работают и в библиотеке, и в просмотрщике, и в дубликатах."""
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    win.show()
    try:
        # Delete, Return, Enter, Left, Right, Space, F2 + цифры 0–9 (оценка)
        keys = {s.key().toString() for s in win._key_shortcuts}
        assert len(win._key_shortcuts) == 17
        assert "F2" in keys
        assert all(str(d) in keys for d in range(10))
        calls: list[object] = []
        monkeypatch.setattr(win, "_delete_selected", lambda: calls.append("del"))
        win._key_delete()
        assert calls[-1] == "del"

        win.pages.setCurrentWidget(win.photo_page)
        monkeypatch.setattr(win.photo_page, "navigate", lambda d: calls.append(("nav", d)))
        win._key_right()
        win._key_left()
        assert calls[-2:] == [("nav", 1), ("nav", -1)]

        win._open_duplicates()
        page = win._dup_page
        monkeypatch.setattr(page, "_delete_checked", lambda: calls.append("dup-del"))
        win._key_delete()
        assert calls[-1] == "dup-del"
    finally:
        win.close()


def test_ui_explains_adaptive_threshold(tmp_path):
    """После поиска пользователь видит, почему порог стал строже."""
    from types import SimpleNamespace

    from app.catalog import Catalog
    from app.views.duplicates import DuplicatesPage

    page = DuplicatesPage(Catalog(tmp_path / "c.db"), str(tmp_path / "t"))
    page._new_ctrl = SimpleNamespace(
        _lazy_semantic=True, exact_groups=[], similar_groups=[]
    )
    page._on_new_finished(False)
    assert "0.95" in page._hash_note_lbl.text()


def test_ann_respects_cancellation_and_minimal_input():
    assert ann_candidates({}) == set()
    assert ann_candidates({"a": np.zeros(424, dtype=np.float32)}) == set()
    embeddings = {"a": np.ones(424, dtype=np.float32), "b": np.ones(424, dtype=np.float32)}
    assert ann_candidates(embeddings, cancel=lambda: True) == set()
