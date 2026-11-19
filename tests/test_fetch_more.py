import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.models import PhotoListModel
from PySide6.QtWidgets import QApplication

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])

m = PhotoListModel(tempfile.mkdtemp(), thumb_size=32)
m._page_size = 3
photos = [
    {"path": f"/p/{i}.jpg", "folder": "/p", "name": f"{i}.jpg",
     "size": 1, "mtime": 1}
    for i in range(10)
]
sections = {3: {"path": "/sub", "name": "sub", "count": 7},
            7: {"path": "/sub2", "name": "sub2", "count": 3}}
m.setPhotos(photos)
m.setSections(sections)

check(m.rowCount() == 3, f"до fetchMore 3 строки (got {m.rowCount()})")
check(m._loaded == 3, f"_loaded=3 (got {m._loaded})")
check(m.canFetchMore(), "canFetchMore до подгрузки")

resets = []
m.modelAboutToBeReset.connect(lambda: resets.append("reset"))
m.fetchMore()
check(len(resets) == 0, "fetchMore не вызывает beginResetModel")
check(m._loaded == 6, f"после 1-го fetchMore _loaded=6 (got {m._loaded})")
check(m.rowCount() == 8, f"после 1-го fetchMore 8 строк (got {m.rowCount()})")

while m.canFetchMore():
    m.fetchMore()
check(m._loaded == 10, f"все фото загружены (got {m._loaded})")
check(m.rowCount() == 14, f"итоговая раскладка 14 строк (got {m.rowCount()})")
check(not m.canFetchMore(), "canFetchMore False после полной загрузки")

headers = [m.sectionAt(r) for r in range(m.rowCount()) if m.kindAt(r) == "header"]
check(len(headers) == 2, f"обе секции на месте (got {len(headers)})")

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
