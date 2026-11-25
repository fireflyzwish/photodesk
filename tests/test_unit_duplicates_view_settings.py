"""Меню «Вид» должно влиять и на результаты поиска дубликатов."""

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["PHOTODESK_CONFIG"] = str(
    Path(tempfile.mkdtemp(prefix="pd-dup-settings-")) / "photodesk.ini"
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main_window import MainWindow  # noqa: E402
from app.models import ROW_PHOTO, PhotoListModel  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def _grid_paths(model):
    return [
        model.data(model.index(r, 0), PhotoListModel.PathRole)
        for r in range(model.rowCount())
        if model.data(model.index(r, 0), PhotoListModel.RowKindRole) == ROW_PHOTO
    ]


def test_duplicates_follow_global_thumb_size_and_sort(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    win = MainWindow(data)
    try:
        folder = tmp_path / "photos"
        folder.mkdir()
        small = folder / "small.jpg"
        big = folder / "big.jpg"
        small.write_bytes(b"a")
        big.write_bytes(b"bb")
        win.catalog.upsert_photos([
            {"path": str(small), "folder": str(folder), "name": small.name,
             "size": 1, "mtime": 1},
            {"path": str(big), "folder": str(folder), "name": big.name,
             "size": 2, "mtime": 2},
        ])

        win._open_duplicates()
        page = win._dup_page
        assert page._grid._delegate._card_key == win._thumb_size_key
        assert page._grid_model.thumb_size == win._thumb_size_px

        paths = [str(small), str(big)]
        page._info = {
            p: {"path": p, "folder": str(folder), "name": Path(p).name,
                "size": 1 if p == str(small) else 2, "mtime": 1 if p == str(small) else 2}
            for p in paths
        }
        page.exact_groups = [paths]
        page._fill_groups(page._groups_exact, page.exact_groups, False)
        app.processEvents()

        win._set_sort("size")
        win._set_sort_dir(True)
        app.processEvents()
        assert page._sort == "size"
        assert page._sort_desc is True
        assert _grid_paths(page._grid_model) == [str(big), str(small)]

        win._set_thumb_size("huge")
        app.processEvents()
        assert page._grid._delegate._card_key == "huge"
        assert page._grid_model.thumb_size == 512
        assert win.grid._delegate._card_key == "huge"
    finally:
        win.close()
