"""Оценки фото от 1 до 10 звёзд."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog  # noqa: E402


def test_rating_roundtrip_and_delete(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    path = str(tmp_path / "a.jpg")
    assert cat.rating_for_photo(path) == 0

    cat.set_rating(path, 7)
    assert cat.rating_for_photo(path) == 7

    cat.set_rating(path, 10)
    assert cat.rating_for_photo(path) == 10
    assert cat.ratings_for_paths([path, str(tmp_path / "b.jpg")]) == {path: 10}

    cat.set_rating(path, 0)
    assert cat.rating_for_photo(path) == 0

    cat.set_rating(path, 4)
    cat.upsert_photos([{"path": path, "folder": str(tmp_path), "name": "a.jpg",
                        "size": 1, "mtime": 1}])
    cat.remove_photos([path])
    assert cat.rating_for_photo(path) == 0


def test_rating_bounds(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    path = str(tmp_path / "a.jpg")
    for bad in (-1, 11):
        try:
            cat.set_rating(path, bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"rating {bad} must be rejected")
