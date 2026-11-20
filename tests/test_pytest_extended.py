import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import pytest
except ModuleNotFoundError:
    print("SKIP: pytest not installed", flush=True)
    raise SystemExit(0) from None

from app.catalog import Catalog
from app.models import PhotoListModel
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def test_fetch_more_all_pages(qapp):
    m = PhotoListModel(tempfile.mkdtemp(), thumb_size=32)
    m._page_size = 4
    photos = [{"path": f"/p/{i}.jpg", "folder": "/p", "name": f"{i}.jpg", "size": 1, "mtime": 1} for i in range(13)]
    m.setPhotos(photos)
    assert m._loaded == 4
    while m.canFetchMore():
        m.fetchMore()
    assert m._loaded == 13
    assert not m.canFetchMore()


def test_fts_tag_search(qapp):
    tmp = Path(tempfile.mkdtemp())
    cat = Catalog(tmp / "c.db")
    cat.upsert_photos([{"path": str(tmp / "a.jpg"), "folder": str(tmp), "name": "apple.jpg", "size": 1, "mtime": 1}])
    cat.apply_tags([str(tmp / "a.jpg")], add=["fruit"])
    res = cat.search_photos("fruit")
    assert [r["name"] for r in res] == ["apple.jpg"]


def test_partial_identity(qapp):
    m = PhotoListModel(tempfile.mkdtemp(), thumb_size=32)
    m._page_size = 2
    photos = [{"path": f"/p/{i}.jpg", "folder": "/p", "name": f"{i}.jpg", "size": 1, "mtime": 1} for i in range(5)]
    m.setPhotos(photos)
    assert m.photoCount() == 2
    # T1.1: единственный источник — _source_list (дубля _all_photos больше нет)
    assert m._source_list[0]["path"] == "/p/0.jpg"
