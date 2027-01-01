"""Поиск дубликатов: порядок ленты группы, выбор группы после удаления, порог похожести."""

import os
import sys
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import hashing  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.config import as_int, settings  # noqa: E402
from app.duplicate_search import DuplicateSearchController, SearchConfig  # noqa: E402
from app.duplicates_util import pair_key  # noqa: E402
from app.hashindex import HashSnapshot  # noqa: E402
from app.views.duplicates import DuplicatesPage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def _page(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    return DuplicatesPage(cat, str(tmp_path / "thumbs"))


def _info(page, files):
    """files: [(path, folder, size, mtime)] → сведения, как их отдаёт каталог."""
    page._info = {
        p: {"path": p, "folder": f, "size": s, "mtime": m, "thumb": None,
            "width": 100, "height": 100, "exif_dt": None, "duration": 0}
        for p, f, s, m in files
    }


def test_size_desc_is_strictly_ordered_across_folders(tmp_path):
    page = _page(tmp_path)
    folders = [str(tmp_path / "a"), str(tmp_path / "b")]
    files = [
        (os.path.join(folders[0], "1.jpg"), folders[0], 500, 1),
        (os.path.join(folders[0], "2.jpg"), folders[0], 9000, 2),
        (os.path.join(folders[1], "3.jpg"), folders[1], 100, 3),
        (os.path.join(folders[1], "4.jpg"), folders[1], 7000, 4),
    ]
    _info(page, files)
    page._sort, page._sort_desc = "size", True
    paths = [f[0] for f in files]
    photos, _sections = page._group_feed(paths, similar=True)
    sizes = [ph["size"] for ph in photos]
    assert sizes == sorted(sizes, reverse=True), sizes


def test_size_asc_ignores_reference_pinning(tmp_path):
    page = _page(tmp_path)
    folders = [str(tmp_path / "a"), str(tmp_path / "b")]
    files = [
        (os.path.join(folders[0], "1.jpg"), folders[0], 500, 1),
        (os.path.join(folders[1], "2.jpg"), folders[1], 50, 2),
        (os.path.join(folders[1], "3.jpg"), folders[1], 900, 3),
    ]
    _info(page, files)
    page._sort, page._sort_desc = "size", False
    photos, _ = page._group_feed([f[0] for f in files], similar=True)
    sizes = [ph["size"] for ph in photos]
    assert sizes == sorted(sizes), sizes


def test_selected_group_survives_member_removal(tmp_path):
    page = _page(tmp_path)
    fa, fb = str(tmp_path / "a"), str(tmp_path / "b")
    x = [os.path.join(fa, f"x{i}.jpg") for i in range(3)]
    y = [os.path.join(fb, f"y{i}.jpg") for i in range(3)]
    _info(page, [(p, fa, 10, 1) for p in x] + [(p, fb, 10, 1) for p in y])
    page.exact_groups = [x, y]
    page.similar_groups = []
    page._rebuild_groups()
    tree = page._groups_exact
    # выбираем группу из второй папки (она не первая в списке)
    target = next(i for i in range(tree.topLevelItemCount())
                  if os.path.dirname(tree.topLevelItem(i).data(0, dup_role())[0]) == fb)
    tree.setCurrentItem(tree.topLevelItem(target))
    # удаляем один файл из выбранной группы
    page.exact_groups = [x, y[:2]]
    page._info.pop(y[2], None)
    page._rebuild_groups()
    cur = tree.currentItem()
    assert cur is not None
    assert set(cur.data(0, dup_role())) == set(y[:2])


def test_selection_stays_on_next_folder_when_group_disappears(tmp_path):
    """Удалили последний дубликат в группе из середины списка — не прыгаем в начало."""
    page = _page(tmp_path)
    folders = [str(tmp_path / f"f{i}") for i in range(6)]
    groups = [[os.path.join(f, f"{i}.jpg") for i in range(2)] for f in folders]
    _info(page, [(p, os.path.dirname(p), 10, 1) for g in groups for p in g])
    page.exact_groups = list(groups)
    page.similar_groups = []
    page._rebuild_groups()
    tree = page._groups_exact
    target = 3
    tree.setCurrentItem(tree.topLevelItem(target))
    expected_next = tree.topLevelItem(target + 1).data(0, dup_role())

    # группа полностью исчезла из результатов (удалены все её файлы)
    gone = set(groups[target])
    for p in gone:
        page._info.pop(p, None)
    page.exact_groups = [g for g in groups if not set(g) & gone]
    page._rebuild_groups()

    cur = tree.currentItem()
    assert cur is not None
    assert tree.indexFromItem(cur).row() == target
    assert set(cur.data(0, dup_role())) == set(expected_next)


def test_delete_checked_skips_paths_deleted_in_previous_pass(tmp_path, monkeypatch):
    import app.views.duplicates as dup_mod
    from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem

    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"x")
    page = _page(tmp_path)
    item = QTreeWidgetItem(["group"])
    item.setData(0, dup_role(), [str(photo), str(tmp_path / "b.jpg")])
    page._groups_exact.addTopLevelItem(item)
    page._groups_exact.setCurrentItem(item)
    page._checked = {str(photo)}
    page.deleted_paths = [str(photo)]

    def _unexpected(*_a, **_k):
        raise AssertionError("удалённый файл не должен попадать в диалог удаления")

    monkeypatch.setattr(dup_mod.QMessageBox, "question", staticmethod(_unexpected))
    page._delete_checked()


def test_prune_tree_removes_only_affected_group(tmp_path):
    from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem

    page = _page(tmp_path)
    tree = QTreeWidget()
    groups = [[f"/p/{i}/a.jpg", f"/p/{i}/b.jpg"] for i in range(3)]
    for paths in groups:
        item = QTreeWidgetItem(["group"])
        item.setData(0, dup_role(), paths)
        tree.addTopLevelItem(item)
    tree.setCurrentItem(tree.topLevelItem(1))

    page._prune_tree(tree, {groups[1][0]})
    assert tree.topLevelItemCount() == 2
    assert tree.indexFromItem(tree.currentItem()).row() == 1


def test_prune_tree_keeps_group_after_one_of_three_deleted(tmp_path):
    from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem

    page = _page(tmp_path)
    tree = QTreeWidget()
    groups = [[f"/p/{i}/a.jpg", f"/p/{i}/b.jpg", f"/p/{i}/c.jpg"] for i in range(2)]
    for paths in groups:
        item = QTreeWidgetItem(["group", "3"])
        item.setData(0, dup_role(), paths)
        tree.addTopLevelItem(item)
    tree.setCurrentItem(tree.topLevelItem(0))

    page._prune_tree(tree, {groups[0][1]})
    assert tree.topLevelItemCount() == 2
    kept = list(tree.topLevelItem(0).data(0, dup_role()))
    assert kept == [groups[0][0], groups[0][2]]
    assert tree.topLevelItem(0).text(1) == "2"
    assert tree.currentItem() is tree.topLevelItem(0)


def dup_role():
    from app.views.duplicates import _ROLE_PATH
    return _ROLE_PATH


def test_similarity_default_is_baseline_81_percent():
    """Зафиксированный рабочий порог ~81 %; ползунок можешь дойти и до 50 %."""
    assert hashing.SIMILAR_MAX_DISTANCE == 7
    assert hashing.SIMILAR_MAX_THRESHOLD == 32
    assert round(hashing.similarity_pct(hashing.SIMILAR_MAX_THRESHOLD)) == 50
    assert hashing.DEFAULT_SIMILAR_THRESHOLD == 12
    assert round(hashing.similarity_pct(hashing.DEFAULT_SIMILAR_THRESHOLD)) == 81


def test_threshold_persistence_roundtrip(tmp_path, monkeypatch):
    """Сохранённый пользователем порог читается новой страницей при старте."""

    s = settings()
    s.setValue("duplicates/similarity_threshold", 16)  # 75 %
    s.sync()
    page = _page(tmp_path)
    assert page._threshold == 16
    assert page._thr_slider.value() == 16
    assert page._thr_val.text() == "75 %"
    # новая страница того же профиля читает то же значение
    page2 = _page(tmp_path)
    assert page2._threshold == 16


def test_threshold_persistence_save_on_change(tmp_path):
    """Перетаскивание слайдера пишет в QSettings немедленно."""

    page = _page(tmp_path)
    assert page._threshold == hashing.DEFAULT_SIMILAR_THRESHOLD
    page._on_threshold_changed(8)  # 87.5 %
    page._thr_timer.start()
    page._thr_timer.timeout.emit()  # форсируем перекластеризацию
    s = settings()
    assert as_int(s.value("duplicates/similarity_threshold"), -1) == 8


def test_feed_drop_moves_file_and_rewrites_groups(tmp_path):
    """Дроп карточки на ленту: файл переезжает в папку-секцию, пути в группах переписываются."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    f1 = src / "a.jpg"
    f2 = src / "b.jpg"
    f1.write_bytes(b"x" * 10)
    f2.write_bytes(b"y" * 10)
    p1, p2 = str(f1), str(f2)
    page = _page(tmp_path)
    page._info = {
        p1: {"path": p1, "folder": str(src), "name": "a.jpg", "size": 10, "mtime": 1,
             "thumb": None, "width": 100, "height": 100, "exif_dt": None, "duration": 0},
        p2: {"path": p2, "folder": str(src), "name": "b.jpg", "size": 10, "mtime": 1,
             "thumb": None, "width": 100, "height": 100, "exif_dt": None, "duration": 0},
    }
    page._searched_once = True
    page.exact_groups = []
    page.similar_groups = [[p1, p2]]
    page._all_similar = [[p1, p2]]
    page._cache_scores = {p1: 90.0, p2: 90.0}

    page._on_feed_drop([p1], str(dst))

    assert not os.path.exists(p1), "файл должен переехать на диск"
    assert os.path.exists(os.path.join(dst, "a.jpg")), "файл должен быть в целевой папке"
    # группы переписаны на новый путь
    new_p = os.path.join(dst, "a.jpg")
    found = any(new_p in g for g in page._all_similar)
    assert found, "новый путь должен быть в мастерах групп"
    assert not any(p1 in g for g in page._all_similar), "старый путь убран из групп"
    # метаданные обновлены (новая папка = новая секция ленты)
    info = page._info.get(new_p) or {}
    assert info.get("folder") == str(dst)


def test_regroup_moves_between_similar_groups(tmp_path):
    """Дроп карточки на группу «Похожие»: файл переносится в целевую группу."""
    page = _page(tmp_path)
    p1, p2, p3, p4 = "/a/1.jpg", "/a/2.jpg", "/b/3.jpg", "/b/4.jpg"
    page._info = {
        p: {"path": p, "folder": os.path.dirname(p), "name": os.path.basename(p),
            "size": 10, "mtime": 1, "thumb": None, "width": 100, "height": 100,
            "exif_dt": None, "duration": 0}
        for p in (p1, p2, p3, p4)
    }
    page._all_similar = [[p1, p2], [p3, p4]]
    page.similar_groups = [g[:] for g in page._all_similar]
    page._searched_once = True

    page._on_regroup([p1], [p3, p4])

    # исходная группа растворилась (остался 1 файл < 2) — p2 больше не в группах
    assert not any(p2 in g for g in page._all_similar)
    # целевая группа теперь содержит перемещённый файл
    assert any(set(g) == {p3, p4, p1} for g in page._all_similar), page._all_similar
    # старые проценты перемещённого файла сброшены
    assert p1 not in page._cache_scores


def test_threshold_slider_range_matches_floor(tmp_path):
    page = _page(tmp_path)
    assert page._thr_slider.maximum() == hashing.SIMILAR_MAX_THRESHOLD
    assert page._thr_slider.value() == hashing.DEFAULT_SIMILAR_THRESHOLD
    assert round(hashing.similarity_pct(page._threshold)) == 81


# --- пограничные dHash-пары: проверка признаками ---------------------------

def _fake_snap(paths):
    n = len(paths)
    return HashSnapshot(
        list(paths),
        np.ones(n, dtype=np.int64),
        np.ones(n, dtype=np.int64),
        np.zeros((n, 4), dtype=np.uint64),
        np.ones(n, dtype=bool),
    )


def test_ensure_info_fills_missing_dimensions_for_cached_photo(tmp_path):
    """Разрешение подгружается даже для файлов, уже бывших в _info без него."""
    from PIL import Image

    p = tmp_path / "a.jpg"
    Image.new("RGB", (123, 77), (10, 20, 30)).save(p)
    cat = Catalog(tmp_path / "c.db")
    cat.upsert_photos([{
        "path": str(p), "folder": str(tmp_path), "name": p.name,
        "size": 1, "mtime": 1,
    }])
    # страница дубликатов использует свой _ensure_info — он тоже должен
    # догружать разрешение, даже если запись уже была в кэше без него
    page = DuplicatesPage(cat, str(tmp_path / "thumbs2"))
    page._info[str(p)] = {"path": str(p), "folder": str(tmp_path), "size": 1, "mtime": 1}
    page._ensure_info([[str(p)]])
    assert page._info[str(p)]["width"] == 123


def test_stale_duplicate_cache_is_shown_with_warning(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "ph")
    os.makedirs(folder)
    a, b = os.path.join(folder, "a.jpg"), os.path.join(folder, "b.jpg")
    for p in (a, b):
        Path(p).write_bytes(b"x")
    photos = [
        {"path": p, "folder": folder, "name": os.path.basename(p), "size": 1, "mtime": 1}
        for p in (a, b)
    ]
    cat.sync_folder(folder, photos)
    sig = cat.scope_signature(None)
    stale = (sig[0] + 1, sig[1], sig[2], sig[3])
    cat.save_duplicate_cache(
        None, hashing.DEFAULT_SIMILAR_THRESHOLD, True, stale, [[a, b]], []
    )
    page = DuplicatesPage(cat, str(tmp_path / "thumbs"))
    assert page._searched_once
    assert [set(g) for g in page.exact_groups] == [{a, b}]
    assert "изменилась" in page._partial_note


def test_scope_choice_persists(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOTODESK_CONFIG", str(tmp_path / "cfg.ini"))
    cat = Catalog(tmp_path / "c.db")
    page = DuplicatesPage(cat, str(tmp_path / "thumbs"), current_folder=str(tmp_path))
    assert page._rb_library.isChecked()
    page._rb_current.setChecked(True)
    page2 = DuplicatesPage(cat, str(tmp_path / "thumbs"), current_folder=str(tmp_path))
    assert page2._rb_current.isChecked()


def test_checkpoint_saves_only_new_pairs(tmp_path):
    """Чекпойнт пишет новые пары и не дублирует уже сохранённые."""
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    ctrl._last_scope = None
    ctrl._last_threshold = 16
    ctrl._checkpoint_interval = 0.0
    a, b, c, d = (f"/lib/{n}.jpg" for n in "abcd")

    ctrl._checkpoint([(a, b, 0.9), (b, c, 0.9)])
    # вторая пачка: одна пара уже сохранялась (и в обратном порядке)
    ctrl._checkpoint([(b, a, 0.9), (c, d, 0.9)])

    partial = cat.load_partial_duplicate_cache(None)
    assert partial is not None
    _exact, similar = partial
    pairs = sorted(tuple(sorted(g)) for g in similar)
    assert pairs == sorted(
        [tuple(sorted((a, b))), tuple(sorted((b, c))), tuple(sorted((c, d)))]
    )

    # повторный чекпойнт без новых пар ничего не добавляет
    ctrl._checkpoint([(a, b, 0.9), (c, d, 0.9)])
    _exact, again = cat.load_partial_duplicate_cache(None)
    assert len(again) == len(similar)


def test_semantic_fallback_compares_all_pairs(tmp_path):
    """Этап Б-2 сравнивает все пары, а не последнюю пару из этапа А."""
    ctrl = DuplicateSearchController(Catalog(tmp_path / "c.db"), str(tmp_path / "thumbs"))
    e1 = np.array([1.0, 0.0, 0.0])
    e2 = np.array([1.0, 0.0, 0.0])
    e3 = np.array([0.0, 1.0, 0.0])
    items = [
        {"path": "/p/1.jpg", "embedding": e1},
        {"path": "/p/2.jpg", "embedding": e2},
        {"path": "/p/3.jpg", "embedding": e3},
    ]

    pairs = ctrl._stage_b_fallback_semantic(
        items, set(), [], SearchConfig(semantic_threshold=0.9)
    )

    assert [(a, b) for a, b, _ in pairs] == [("/p/1.jpg", "/p/2.jpg")]


def test_partial_save_final_writes_groups_and_clears_pairs(tmp_path):
    """Характеризация: финальный _partial_save заменяет чекпойнт-пары группами."""
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    ctrl._last_scope = None
    ctrl._last_threshold = 16
    ctrl._checkpoint_interval = 0.0
    a, b, c, d = (f"/lib/{n}.jpg" for n in "abcd")
    ctrl._checkpoint([(a, b, 0.9)])
    assert cat.load_partial_duplicate_cache(None) is not None

    # final=False ничего не трогает: промежуточные пары — работа чекпойнтов
    ctrl._partial_save([], [], final=False)
    partial = cat.load_partial_duplicate_cache(None)
    assert partial is not None and partial[1] == [[a, b]]

    # final=True: старые пары удаляются, на их место встают готовые группы
    ctrl._partial_save([[a, b, c]], [[d]], final=True)
    exact, similar = cat.load_partial_duplicate_cache(None)
    assert exact == [[a, b, c]]
    assert similar == [[d]]


def test_partial_save_survives_catalog_failure(tmp_path, monkeypatch):
    """Характеризация: сбой записи БД при финальном сохранении не роняет поиск."""
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    ctrl._last_scope = None
    ctrl._last_threshold = 16

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(cat, "save_partial_duplicate_cache", boom)
    monkeypatch.setattr(cat, "drop_partial_duplicate_cache", boom)
    # не должно бросить исключение — ошибки кэша глушатся в лог
    ctrl._partial_save([["/p/a.jpg", "/p/b.jpg"]], [], final=True)


def test_pending_checkpoint_is_hidden_from_normal_recovery(tmp_path):
    """Пары до этапа В видны только при восстановлении после сбоя."""
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    ctrl._last_scope = None
    ctrl._last_threshold = 16
    ctrl._checkpoint_interval = 0.0

    ctrl._checkpoint([("/p/a.jpg", "/p/b.jpg", 0.9)], pending=True)
    assert cat.load_partial_duplicate_cache(None) is None
    partial = cat.load_partial_duplicate_cache(None, include_pending=True)
    assert partial is not None and partial[1] == [["/p/a.jpg", "/p/b.jpg"]]

    # отмена переписывает частичный кэш уже подтверждёнными парами
    ctrl._replace_partial_pairs([("/p/a.jpg", "/p/b.jpg", 0.9)])
    partial = cat.load_partial_duplicate_cache(None)
    assert partial is not None and partial[1] == [["/p/a.jpg", "/p/b.jpg"]]


def test_search_start_drops_stale_partial_rows(tmp_path):
    """Новый поиск не смешивается с хвостами аварийно прерванного."""
    cat = Catalog(tmp_path / "c.db")
    cat.save_partial_duplicate_cache(None, 16, False, [], [["/x/a.jpg", "/x/b.jpg"]])
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))

    ctrl._run(SearchConfig())

    assert cat.load_partial_duplicate_cache(None) is None


def test_cluster_verified_pairs_groups_series_of_three_and_survives_star():
    """Серия из 3+ фото — одна группа; большая звезда >12 не роняет кластеризацию."""
    from app.duplicates_util import cluster_verified_pairs

    # Треугольник A-B-C (три похожих файла) → группа из 3, а не пары.
    a, b, c = "/p/a.jpg", "/p/b.jpg", "/p/c.jpg"
    groups = cluster_verified_pairs([(a, b, 0.9, {}), (b, c, 0.9, {}), (a, c, 0.9, {})])
    assert len(groups) == 1 and set(groups[0]) == {a, b, c}

    # Звезда: центр + 16 листьев. Старый код падал здесь с TypeError
    # (dict & set), когда после первого куска оставались «осиротевшие»
    # вершины без рёбер между собой.
    center = "/p/center.jpg"
    leaves = [f"/p/leaf{i:02d}.jpg" for i in range(16)]
    star_pairs = [(center, leaf, 0.9, {}) for leaf in leaves]
    groups = cluster_verified_pairs(star_pairs)
    assert max(len(g) for g in groups) <= 12
    assert sorted(p for g in groups for p in g) == sorted([center, *leaves])


def test_search_error_is_reported_separately_from_cancel(tmp_path, monkeypatch):
    """Сбой контроллера выставляет last_error и не маскируется под отмену."""
    from app.duplicate_search import DuplicateSearchController, SearchConfig

    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    seen: list[bool] = []
    ctrl.finished.connect(lambda cancelled: seen.append(bool(cancelled)))

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ctrl, "_compute_exact_groups", boom)
    ctrl._run(SearchConfig())
    app.processEvents()
    assert ctrl.last_error and "RuntimeError" in ctrl.last_error
    assert not ctrl.searching
    assert seen == [True]


def test_failed_search_does_not_show_partial_pairs_as_groups(tmp_path):
    """При ошибке поиска чекпойнт-пары не выдаются за группы «похожих»."""
    cat = Catalog(tmp_path / "c.db")
    cat.save_partial_duplicate_cache(None, 16, False, [], [["/lib/a.jpg", "/lib/b.jpg"], ["/lib/b.jpg", "/lib/c.jpg"]])
    page = DuplicatesPage(cat, str(tmp_path / "thumbs"))

    class FakeCtrl:
        last_error = "RuntimeError: boom"
        exact_groups = []
        similar_groups = []
        pair_pct = {}
        searching = False

    page._new_ctrl = FakeCtrl()
    page.searching = True
    page._on_new_finished(True)
    assert page.similar_groups == []
    assert "Ошибка поиска" in page._hash_note_lbl.text()
    # финальный кэш не заполнен парами
    assert cat.load_duplicate_cache(None, 16, True, cat.scope_signature(None), allow_stale=True) is None
    # а частичные пары всё же собираются в связные группы, если восстанавливаются
    assert page._cluster_partial_groups([["/x/a.jpg", "/x/b.jpg"], ["/x/b.jpg", "/x/c.jpg"]]) == [
        ["/x/a.jpg", "/x/b.jpg", "/x/c.jpg"]
    ] or set(
        page._cluster_partial_groups([["/x/a.jpg", "/x/b.jpg"], ["/x/b.jpg", "/x/c.jpg"]])[0]
    ) == {"/x/a.jpg", "/x/b.jpg", "/x/c.jpg"}


def test_interrupted_search_without_scores_is_not_shown(tmp_path):
    """После аварийного закрытия чекпойнты показываются как группы."""
    cat = Catalog(tmp_path / "c.db")
    folder = tmp_path / "ph"
    folder.mkdir()
    names = ("a.jpg", "b.jpg", "c.jpg")
    for n in names:
        (folder / n).write_bytes(b"x")
    cat.sync_folder(
        str(folder),
        [
            {"path": str(folder / n), "folder": str(folder), "name": n,
             "size": 1, "mtime": 1}
            for n in names
        ],
    )
    a, b, c = (str(folder / n) for n in names)
    # чекпойнт сохранил две пары, общий файл b связывает их в один кластер
    cat.save_partial_duplicate_cache(None, 16, False, [], [[a, b], [b, c]])

    page = DuplicatesPage(cat, str(tmp_path / "thumbs"))
    assert page._searched_once
    # частичный кэш без реальных оценок больше не показывается как результат
    assert page.similar_groups == []
    assert "прерван" in page._hash_note_lbl.text()
    # «Найти» не принимает частичный кэш за готовый: должен идти пересчёт
    assert page._load_cached_results(allow_partial=False) is False




def test_stage_c_verify_acceptance_contract(tmp_path, monkeypatch):
    """Характеризация этапа В: ORB-инлайеры принимают пару, иначе отсев."""
    import app.duplicates_verify as verify_mod

    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    cfg = SearchConfig(
        use_faces=False, use_objects=False,
        semantic_threshold=0.5, orb_min_inliers=4,
    )

    class FakeStore:
        inliers = 0

        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, path, *_rest):
            return True

        def match_pair(self, a, b):
            return FakeStore.inliers

    monkeypatch.setattr(verify_mod, "FeatureStore", FakeStore)
    pairs = [("/p/a.jpg", "/p/b.jpg", 0.9)]

    # Отсев: инлайеров меньше порога, сходство ниже semantic_threshold
    FakeStore.inliers = 0
    assert ctrl._stage_c_verify(pairs, cfg) == []
    assert ctrl.pair_pct == {}

    # Приём: инлайеров достаточно — пара и pair_pct в обе стороны
    FakeStore.inliers = 4
    out = ctrl._stage_c_verify(pairs, cfg)
    assert len(out) == 1 and out[0][:3] == ("/p/a.jpg", "/p/b.jpg", 0.9)
    assert out[0][3]["orb_inliers"] == 4
    assert ctrl.pair_pct[("/p/a.jpg", "/p/b.jpg")] == 0.9
    assert ctrl.pair_pct[("/p/b.jpg", "/p/a.jpg")] == 0.9


def test_stage_c_verify_falls_back_to_semantic_on_orb_error(tmp_path, monkeypatch):
    """Характеризация: сбой ORB не отбрасывает пару с высоким сходством."""
    import app.duplicates_verify as verify_mod

    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    cfg = SearchConfig(use_faces=False, use_objects=False, semantic_threshold=0.5)

    class BrokenStore:
        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, path, *_rest):
            raise RuntimeError("no orb")

        def match_pair(self, a, b):
            raise RuntimeError("no orb")

    monkeypatch.setattr(verify_mod, "FeatureStore", BrokenStore)
    out = ctrl._stage_c_verify([("/p/a.jpg", "/p/b.jpg", 0.9)], cfg)
    assert len(out) == 1 and out[0][:3] == ("/p/a.jpg", "/p/b.jpg", 0.9)
    # а пара со сходством ниже порога при сбое ORB отбрасывается
    out2 = ctrl._stage_c_verify([("/p/c.jpg", "/p/d.jpg", 0.4)], cfg)
    assert out2 == []


def test_stage_c_verify_cancel_stops(tmp_path):
    """Характеризация: отмена до начала не верифицирует ничего."""
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    ctrl._cancel.set()
    cfg = SearchConfig(use_faces=False, use_objects=False)
    assert ctrl._stage_c_verify([("/p/a.jpg", "/p/b.jpg", 0.9)], cfg) == []
