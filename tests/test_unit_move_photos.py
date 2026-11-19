"""Нативные pytest-тесты для Catalog.move_photos."""

import os
from pathlib import Path

import pytest
from app.catalog import Catalog
from PIL import Image


def _make(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), (10, 20, 30)).save(path, "JPEG", quality=90)


def _insert(cat: Catalog, path: Path):
    st = path.stat()
    conn = cat._conn()
    conn.execute(
        "INSERT OR REPLACE INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
        (os.path.normpath(str(path)), os.path.normpath(str(path.parent)),
         path.name, int(st.st_size), int(st.st_mtime)),
    )
    conn.execute(
        "INSERT OR IGNORE INTO folders(path,name,photo_count) VALUES(?,?,0)",
        (os.path.normpath(str(path.parent)), path.parent.name),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def tmp_lib(tmp_path: Path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    f1 = src / "a.jpg"
    f2 = src / "b.jpg"
    _make(f1)
    _make(f2)
    cat = Catalog(tmp_path / "catalog.db")
    _insert(cat, f1)
    _insert(cat, f2)
    return tmp_path, src, dst, cat, f1, f2


def test_basic_move(tmp_lib):
    tmp, src, dst, cat, f1, f2 = tmp_lib
    f1.rename(dst / "a.jpg")
    f1_new = dst / "a.jpg"
    cat.move_photos([(str(f1), str(f1_new))])
    rows = cat.get_photos(str(dst))
    assert any(os.path.normpath(r["path"]) == os.path.normpath(str(f1_new)) for r in rows)
    assert all(os.path.normpath(r["path"]) != os.path.normpath(str(f1)) for r in cat.get_photos(str(src)))


def test_case_insensitive_path(tmp_lib):
    tmp, src, dst, cat, f1, f2 = tmp_lib
    f2.rename(dst / "b.jpg")
    f2_new = dst / "b.jpg"
    swapped = os.path.normpath(str(f2)).swapcase()
    assert swapped != os.path.normpath(str(f2))
    cat.move_photos([(swapped, str(f2_new))])
    rows_b = [r for r in cat.get_photos(str(dst)) if os.path.basename(r["path"]).lower() == "b.jpg"]
    assert len(rows_b) == 1
    assert rows_b[0]["size"] > 0


def test_idempotent(tmp_lib):
    tmp, src, dst, cat, f1, f2 = tmp_lib
    f2.rename(dst / "b.jpg")
    f2_new = dst / "b.jpg"
    cat.move_photos([(os.path.normpath(str(f2)).swapcase(), str(f2_new))])
    cat.move_photos([(str(f2), str(f2_new))])
    rows = [r for r in cat.get_photos(str(dst)) if os.path.basename(r["path"]).lower() == "b.jpg"]
    assert len(rows) == 1
    assert rows[0]["size"] > 0


def test_missing_string_creates_minimal(tmp_lib):
    tmp, src, dst, cat, f1, f2 = tmp_lib
    ghost = tmp / "ghost.jpg"
    cat.move_photos([(str(tmp / "nope.jpg"), str(ghost))])
    rows = [r for r in cat.get_photos(str(tmp)) if os.path.basename(r["path"]).lower() == "ghost.jpg"]
    assert len(rows) == 1


def test_returns_cached_thumb(tmp_lib):
    tmp, src, dst, cat, f1, f2 = tmp_lib
    tfile = tmp / "t.jpg"
    _make(tfile)
    _insert(cat, tfile)
    thumb_path = tmp / "t_thumb.jpg"
    conn = cat._conn()
    conn.execute("UPDATE photos SET thumb=? WHERE path=?", (str(thumb_path), os.path.normpath(str(tfile))))
    conn.commit()
    conn.close()
    tfile.rename(tmp / "t2.jpg")
    returned = cat.move_photos([(str(tfile), str(tmp / "t2.jpg"))])
    assert isinstance(returned, list) and len(returned) == 1
    assert returned[0][1] == str(thumb_path)