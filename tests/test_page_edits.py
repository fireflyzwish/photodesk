import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF, Qt
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog import Catalog
from app.models import PhotoListModel
from app.views.photo_page import PhotoPage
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
tmp = Path(tempfile.mkdtemp(prefix="pd_page_"))

img = Image.new("RGB", (100, 80), (255, 0, 0))
img.save(tmp / "a.jpg", "JPEG", quality=95)
img.save(tmp / "b.jpg", "JPEG", quality=95)

thumbs = tmp / "thumbs"
thumbs.mkdir()
catalog = Catalog(tmp / "db.sqlite")
photos = [
    {"path": str(tmp / "a.jpg"), "folder": str(tmp), "name": "a.jpg",
     "size": (tmp / "a.jpg").stat().st_size, "mtime": int((tmp / "a.jpg").stat().st_mtime)},
    {"path": str(tmp / "b.jpg"), "folder": str(tmp), "name": "b.jpg",
     "size": (tmp / "b.jpg").stat().st_size, "mtime": int((tmp / "b.jpg").stat().st_mtime)},
]
catalog.upsert_photos(photos)
photos[0]["thumb"] = None
photos[1]["thumb"] = None

model = PhotoListModel(str(thumbs))
model.setPhotos(photos)

page = PhotoPage(model)
page.resize(1200, 800)
page.show()
app.processEvents()
edited = []
page.photoEdited.connect(lambda p: edited.append(p))

page.open(0)
check(page._pos == 0, "page opened at 0")

# --- клик/протяжка по таймлайну: seek не падает (был AttributeError) ------
page.seek_slider.setRange(0, 1000)
app.processEvents()
sl = page.seek_slider
check(sl.width() > 30, "seek: у таймлайна есть ненулевая ширина")
page._seek_to_position(0)
check(sl.value() == 0, "seek: клик у левого края → начало")
page._seek_to_position(sl.width())
check(sl.value() == 1000, "seek: клик у правого края → конец")
page._seek_to_position(sl.width() / 2)
mid = sl.value()
check(400 <= mid <= 600, f"seek: клик в середине → около половины ({mid})")

# --- button labels must fit (no elision/clipping): text width < button width
app.processEvents()
for btn in (page.crop_btn, page.crop_apply_btn, page.crop_cancel_btn,
            page.apply_btn, page.discard_btn, page.reveal_btn):
    from PySide6.QtGui import QFontMetrics
    fm = QFontMetrics(btn.font())
    text_w = fm.horizontalAdvance(btn.text())
    inner_w = btn.width() - 24  # padding + border
    check(text_w <= inner_w, f"button text fits: '{btn.text()}' {text_w}<={inner_w}")

# --- rotate via button
page._rotate(1)
check(page._rotations[str(tmp / "a.jpg")] == 90.0, "rotation stored 90")
check(page.view.rotation() == 90, "view rotation 90")

# --- angle spin real-time
page.angle_spin.setValue(45.0)
check(abs(page._rotations[str(tmp / "a.jpg")] - 135.0) < 0.01, "spin adds to 90 -> 135")

# --- flip
page._flip_h()
check(page._flips[str(tmp / "a.jpg")] == (True, False), "flip_h stored")

# --- crop selection
page._toggle_crop()
check(page.view.inCropMode(), "crop mode on")
check(page.crop_apply_btn.isEnabled() and page.crop_cancel_btn.isEnabled(), "crop buttons enabled in mode")
fm = QFontMetrics(page.crop_btn.font())
check(fm.horizontalAdvance(page.crop_btn.text()) <= page.crop_btn.width() - 24,
      f"crop button text in mode fits: '{page.crop_btn.text()}'")
page.view._crop_local_rect = QRectF(10, 10, 40, 30)
page.view.applyCrop()
check(page._crops[str(tmp / "a.jpg")] is not None, "crop stored on page")
check(not page.crop_apply_btn.isEnabled(), "crop buttons disabled after apply")
check(page.crop_btn.text() == "Выделить область", "crop button text reset")

# --- apply exports non-destructively to a new file
size_before = (tmp / "a.jpg").stat().st_size
page._apply_changes()
pump(2.0)
edited_path = str(tmp / "a_edited.jpg")
check(len(edited) == 1 and edited[0] == edited_path, "photoEdited emitted (new file)")
path_a = str(tmp / "a.jpg")
check(path_a not in page._rotations and path_a not in page._flips and path_a not in page._crops,
      "edit state cleared after apply")
# оригинал не тронут
check((tmp / "a.jpg").stat().st_size == size_before, "original unchanged")
im = Image.open(tmp / "a_edited.jpg")
# crop 40x30 then rot45 expand -> larger; must not be 100x80 anymore
check(im.size != (100, 80), f"exported file size={im.size}")
check(page.angle_spin.value() == 0.0, "angle spin reset")

# --- discard resets without touching file
page.open(1)
page._rotate(1)
page._flip_v()
check(str(tmp / "b.jpg") in page._rotations, "b has rotation")
mtime_b = (tmp / "b.jpg").stat().st_mtime
page._discard_changes()
check(str(tmp / "b.jpg") not in page._rotations, "discard clears rotation")
check((tmp / "b.jpg").stat().st_mtime == mtime_b, "discard did not touch file")
check(page.view.rotation() == 0, "view rotation reset")

# --- navigate back restores state of a (cleared) and keeps nothing
page.open(0)
check(page.view.rotation() == 0, "a state cleared, view shows 0 rotation")

# --- model invalidatePhoto
old = model._photos[0].get("thumb")
model._photos[0]["thumb"] = str(thumbs / "x.jpg"
)
ret = model.invalidatePhoto(path_a, 111, 222)
check(ret == str(thumbs / "x.jpg"), "invalidatePhoto returns old thumb")
check(model._photos[0]["size"] == 111 and model._photos[0]["mtime"] == 222, "stat updated in model")
check(model._photos[0]["thumb"] is None, "thumb cleared")

# --- catalog update_photo_stat
catalog.update_photo_stat(path_a, 555, 666)
rows = catalog.get_photos(str(tmp))
row = next(r for r in rows if r["path"] == path_a)
check(row["size"] == 555 and row["mtime"] == 666, "catalog stat updated")

# --- model emits thumbRequested after invalidate (regeneration)
got_req = []
model.thumbRequested.connect(lambda p, e, s: got_req.append((p, e, s)))
model.invalidatePhoto(path_a, 777, 888)
check(any(p == path_a for p, e, s in got_req), "thumb re-requested after invalidate")

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
