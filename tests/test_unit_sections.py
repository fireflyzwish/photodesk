"""Нативные pytest-тесты для подсчёта папок/фото в Catalog."""

import os
from pathlib import Path

from app.catalog import Catalog
from PIL import Image


def _make(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), (10, 20, 30)).save(path, "JPEG", quality=90)


def test_subfolder_counts(tmp_path: Path):
    root = tmp_path / "root"
    c1 = root / "child1"
    c2 = root / "child2"
    _make(c1 / "a.jpg")
    _make(c2 / "b.jpg")
    _make(c2 / "c.jpg")

    cat = Catalog(tmp_path / "catalog.db")
    # вставим фото напрямую
    for p in [c1 / "a.jpg", c2 / "b.jpg", c2 / "c.jpg"]:
        st = p.stat()
        conn = cat._conn()
        conn.execute(
            "INSERT OR REPLACE INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
            (os.path.normpath(str(p)), os.path.normpath(str(p.parent)), p.name, int(st.st_size), int(st.st_mtime)),
        )
        conn.execute(
            "INSERT OR IGNORE INTO folders(path,parent,name,photo_count) VALUES(?,?,?,0)",
            (os.path.normpath(str(p.parent)), os.path.normpath(str(root)), p.parent.name),
        )
        conn.commit()
        conn.close()
    # root folder row
    conn = cat._conn()
    conn.execute("INSERT OR IGNORE INTO folders(path,parent,name,photo_count) VALUES(?,?,?,0)",
                 (os.path.normpath(str(root)), None, root.name))
    conn.commit()
    conn.close()

    subs = cat.subfolder_counts(str(root))
    assert len(subs) == 2
    counts = {s["name"]: s["count"] for s in subs}
    assert counts.get("child1") == 1
    assert counts.get("child2") == 2


def test_actual_folder_counts(tmp_path: Path):
    root = tmp_path / "root"
    _make(root / "x.jpg")
    _make(root / "y.jpg")
    cat = Catalog(tmp_path / "catalog.db")
    for p in [root / "x.jpg", root / "y.jpg"]:
        st = p.stat()
        conn = cat._conn()
        conn.execute(
            "INSERT OR REPLACE INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
            (os.path.normpath(str(p)), os.path.normpath(str(root)), p.name, int(st.st_size), int(st.st_mtime)),
        )
        conn.commit()
        conn.close()
    counts = cat.actual_folder_counts()
    assert counts.get(os.path.normpath(str(root))) == 2