"""Регрессии фильтра по оценке (min_rating) на SQL-слое библиотеки.

Покрывает все точки, куда пробрасывается порог: страницы поддерева,
счётчик, позиции/заголовки секций, поиск (LIKE/FTS/пустой запрос),
выборки по тегам и по оценкам. Без фильтра (min_rating=0) поведение
не должно меняться — это тоже проверяется.
"""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from app.catalog import Catalog  # noqa: E402

# путь → оценка (0 — без оценки)
_RATINGS = {
    "/root/a1.jpg": 8,
    "/root/a2.jpg": 4,
    "/root/a3.jpg": 0,
    "/root/sub/b1.jpg": 6,
    "/root/sub/b2.jpg": 0,
    "/root/sub/b3.jpg": 2,
}


def _rows() -> list[dict]:
    rows = []
    for i, path in enumerate(sorted(_RATINGS)):
        folder, _, name = path.rpartition("/")
        rows.append({
            "path": path,
            "folder": folder,
            "name": name,
            "size": 100 + i,
            "mtime": 1_700_000_000 + i,
        })
    return rows


@pytest.fixture()
def cat(tmp_path) -> Catalog:
    c = Catalog(tmp_path / "c.db")
    c.upsert_photos(_rows())
    for path, stars in _RATINGS.items():
        if stars:
            c.set_rating(path, stars)
    c.apply_tags(["/root/a1.jpg", "/root/sub/b1.jpg"], add=("trip",))
    c.apply_tags(["/root/a2.jpg"], add=("work",))
    return c


def _paths(photos: list[dict]) -> list[str]:
    return [p["path"] for p in photos]


def test_count_subtree_min_rating(cat):
    assert cat.count_photos_subtree("/root") == 6
    assert cat.count_photos_subtree("/root", min_rating=0) == 6
    assert cat.count_photos_subtree("/root", min_rating=4) == 3   # a1, a2, b1
    assert cat.count_photos_subtree("/root", min_rating=6) == 2   # a1, b1
    assert cat.count_photos_subtree("/root", min_rating=8) == 1   # только a1
    assert cat.count_photos_subtree("/root", min_rating=10) == 0  # выше максимума
    # испорченное значение не должно ронять запрос (как и везде в репозитории)
    assert cat.count_photos_subtree("/root", min_rating="x") == 6
    assert cat.count_photos_subtree("/root", min_rating=None) == 6


def test_subtree_full_and_pages_consistent_with_filter(cat):
    full = cat.get_photos_subtree("/root", "name", False, min_rating=4)
    assert _paths(full) == ["/root/a1.jpg", "/root/a2.jpg", "/root/sub/b1.jpg"]
    # склейка страниц обязана совпадать с полным результатом —
    # иначе виртуальная модель рисует строки в ином порядке, чем заголовки
    page = cat.get_photos_subtree_page("/root", "name", False, 0, 2, min_rating=4)
    page2 = cat.get_photos_subtree_page("/root", "name", False, 2, 2, min_rating=4)
    assert _paths(page + page2) == _paths(full)
    assert cat.count_photos_subtree("/root", min_rating=4) == len(full)
    # без фильтра — как и раньше
    assert len(cat.get_photos_subtree("/root", min_rating=0)) == 6


def test_positions_and_sections_follow_filter(cat):
    positions = cat.subtree_first_positions("/root", "name", False, min_rating=6)
    # среди фото ≥6★ порядок: a1 (0), b1 (1) — подкаталог начинается с 1
    assert positions["/root/sub"] == 1
    # секции строятся по тем же позициям; подпапка есть, прямые фото — не секция
    sections = cat.folder_sections("/root", "name", False, min_rating=6)
    assert list(sections) == [1]
    assert sections[1]["path"] == "/root/sub"
    # при min_rating=0 позиция подпапки — первое её фото b1 на месте 3
    # (a1=0, a2=1, a3=2, b1=3 в сортировке по имени)
    pos0 = cat.subtree_first_positions("/root", "name", False)["/root/sub"]
    sections0 = cat.folder_sections("/root", "name", False)
    assert list(sections0) == [pos0]
    assert sections0[pos0]["path"] == "/root/sub"


def test_search_min_rating(cat):
    # короткий запрос → LIKE-ветка (OR-группа в скобках + фильтр оценки)
    got = _paths(cat.search_photos("a", min_rating=4))
    assert got == ["/root/a1.jpg", "/root/a2.jpg"]
    # длинный запрос → FTS-ветка (индекс заполняется триггером upsert):
    # «jpg» есть во всех именах, фильтр оценки обязан сработать и здесь
    got = _paths(cat.search_photos("jpg", min_rating=6))
    assert sorted(got) == ["/root/a1.jpg", "/root/sub/b1.jpg"]
    # пустой запрос = обзор «все фото»
    got = _paths(cat.search_photos("", min_rating=4))
    assert got == ["/root/a1.jpg", "/root/a2.jpg", "/root/sub/b1.jpg"]
    # get_all_photos — та же ветка, что и обзор
    assert len(cat.get_all_photos(min_rating=6)) == 2
    # без фильтра старое поведение сохраняется
    assert len(cat.search_photos("a")) == 3
    assert len(cat.get_all_photos()) == 6


def test_photos_with_tag_min_rating(cat):
    assert _paths(cat.photos_with_tag("trip")) == ["/root/a1.jpg", "/root/sub/b1.jpg"]
    assert _paths(cat.photos_with_tag("trip", min_rating=7)) == ["/root/a1.jpg"]
    # любой из тегов: trip (a1 8★, b1 6★) + work (a2 4★)
    assert len(cat.photos_with_any_tag(min_rating=4)) == 3
    assert len(cat.photos_with_any_tag(min_rating=7)) == 1
    assert len(cat.photos_with_any_tag()) == 3


def test_photos_with_ratings_min_rating(cat):
    # семантика существующая: фото папки «напрямую» (folder=?), сверху с высокой оценкой
    all_rated = cat.photos_with_ratings("/root")
    assert _paths(all_rated) == ["/root/a1.jpg", "/root/a2.jpg"]
    filtered = cat.photos_with_ratings("/root", min_rating=5)
    assert _paths(filtered) == ["/root/a1.jpg"]
    # без указания папки — вся база (здесь уже и b1 6★, b3 2★)
    assert _paths(cat.photos_with_ratings()) == [
        "/root/a1.jpg", "/root/sub/b1.jpg", "/root/a2.jpg", "/root/sub/b3.jpg",
    ]
    assert len(cat.photos_with_ratings(min_rating=4)) == 3
    assert len(cat.photos_with_ratings(min_rating=7)) == 1


def test_tagged_and_rated_subtree_include_child_folders(cat):
    """Корень без собственных фото: теги/оценённые из вложенных папок видны."""
    nested = "/top/sub/x.jpg"
    cat.upsert_photos([{
        "path": nested, "folder": "/top/sub", "name": "x.jpg", "size": 1, "mtime": 1,
    }])
    cat.apply_tags([nested], add=("nested",))
    cat.set_rating(nested, 7)

    # точный режим (как раньше) не захватывает вложенные папки
    assert _paths(cat.photos_with_any_tag(folder="/top", subtree=False)) == []
    assert _paths(cat.photos_with_ratings("/top")) == []
    # поддерево — то, что нужно дереву папок
    assert nested in _paths(cat.photos_with_any_tag(folder="/top", subtree=True))
    assert nested in _paths(cat.photos_with_ratings("/top", subtree=True))
    assert nested in _paths(cat.photos_with_any_tag(folder="/top/sub", subtree=True))
