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
    app = QApplication.instance() or QApplication([])
    yield app


def test_fetch_more_no_reset(qapp):
    m = PhotoListModel(tempfile.mkdtemp(), thumb_size=32)
    m._page_size = 3
    photos = [{"path": f"/p/{i}.jpg", "folder": "/p", "name": f"{i}.jpg", "size": 1, "mtime": 1} for i in range(10)]
    sections = {3: {"path": "/sub", "name": "sub", "count": 7}}
    m.setPhotos(photos)
    m.setSections(sections)
    assert m.rowCount() == 3
    resets = []
    m.modelAboutToBeReset.connect(lambda: resets.append(1))
    m.fetchMore()
    assert resets == []
    assert m._loaded == 6
    assert m.canFetchMore()


def test_fts_migration(qapp):
    tmp = Path(tempfile.mkdtemp())
    cat = Catalog(tmp / "c.db")
    # старая схема уже мигрирована; FTS доступен
    cat.upsert_photos([{"path": str(tmp / "a.jpg"), "folder": str(tmp), "name": "apple.jpg", "size": 1, "mtime": 1}])
    res = cat.search_photos("app")
    assert [r["name"] for r in res] == ["apple.jpg"]
