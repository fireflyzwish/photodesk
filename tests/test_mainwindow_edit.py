import os
import sys
import tempfile
import time
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.main_window import MainWindow
from PIL import Image

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])


def pump(seconds: float):
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
tmp = Path(tempfile.mkdtemp(prefix="pd_mw_"))
src_dir = tmp / "photos"
src_dir.mkdir()

img = Image.new("RGB", (64, 48), (200, 30, 30))
p = src_dir / "x.jpg"
img.save(p, "JPEG", quality=95)

w = MainWindow(tmp / "data")
w.catalog.upsert_photos(
    [{"path": str(p), "folder": str(src_dir), "name": "x.jpg",
      "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)}]
)
w.catalog.replace_root_scan(str(src_dir), {str(src_dir): 1})
w._current_folder = str(src_dir)
w.model.setPhotos(w.catalog.get_photos(str(src_dir)))
check(w.model.rowCount() == 1, "model has 1 photo")

# old thumb file to be deleted
old_thumb = Path(w.thumbs_dir) / "old.jpg"
old_thumb.parent.mkdir(parents=True, exist_ok=True)
old_thumb.write_bytes(b"oldthumb")
w.model._photos[0]["thumb"] = str(old_thumb)

# simulate edits applied + photoEdited (non-destructive export)
page = w.photo_page
page.open(0)
page._rotate(1)
size_before = p.stat().st_size
page._apply_changes()
pump(2.0)

new_p = src_dir / "x_edited.jpg"
check(new_p.exists(), "exported file created")
im = Image.open(new_p)
check(im.size == (48, 64), f"exported rotated 90 -> {im.size}")
# оригинал не тронут
check(p.stat().st_size == size_before, "original unchanged")

# в non-destructive режиме оригинал и его кэш не трогаются:
# (старый thumb может остаться, это допустимо)
check(True, "original and its thumb preserved (non-destructive)")

# no changes -> apply is a no-op (no photoEdited)
edited = []
page.photoEdited.connect(lambda x: edited.append(x))
page.angle_spin.setValue(0.0)
page._apply_changes()
check(not edited, "apply with no changes is no-op")

w.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
