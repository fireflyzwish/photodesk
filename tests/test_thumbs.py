"""Цепочка превью: атомарная запись, retry с лимитом, устойчивость к сбоям."""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import imaging
from app.main_window import MainWindow
from app.models import MAX_THUMB_ATTEMPTS, PhotoListModel
from app.workers import thumb_dest_for
from PIL import Image

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_thumbs_"))
src = tmp / "photos"
src.mkdir()
img = src / "x.jpg"
Image.new("RGB", (64, 48), (200, 30, 30)).save(img, "JPEG", quality=95)

# --- imaging.process_image: атомарная запись -----------------------------
thumbs = tmp / "thumbs"
thumbs.mkdir(parents=True)
dest = str(thumbs / "x.jpg")
w_, h_, _ = imaging.process_image(str(img), dest, 32)
check(os.path.exists(dest), "эскиз записан")
check(not os.path.exists(dest + ".part"), "временный .part удалён")
check((w_, h_) == (64, 48), "размеры исходника читаются")

# битый файл кэша заменяется валидным
with open(dest, "wb") as f:
    f.write(b"not a jpeg at all")
imaging.process_image(str(img), dest, 32)
check(not QPixmap(dest).isNull(), "битый файл кэша заменён валидным")

# --- модель: setThumb(width=0) не затирает метаданные --------------------
win = MainWindow(tmp / "data")
win.catalog.upsert_photos([
    {"path": str(img), "folder": str(src), "name": "x.jpg",
     "size": img.stat().st_size, "mtime": int(img.stat().st_mtime)},
])
win.catalog.replace_root_scan(str(src), {str(src): 1})
win._current_folder = str(src)
win.model.setPhotos(win.catalog.get_photos(str(src)))
check(win.model.rowCount() == 1, "модель содержит фото")

photo = win.model.photoAt(0)
photo["width"], photo["height"] = 1234, 567
photo["exif_dt"] = "2024:01:01 10:00:00"
win.model._pixmaps.pop(str(img), None)
win.model.setThumb(str(img), dest, 0, 0, "")
check(win.model.photoAt(0)["width"] == 1234, "setThumb(width=0) сохранил ширину")
check(win.model.photoAt(0)["height"] == 567, "setThumb сохранил высоту")
check(win.model.photoAt(0)["exif_dt"] == "2024:01:01 10:00:00", "exif_dt сохранён")
check(str(img) in win.model._pixmaps, "setThumb сохранил pixmap")

# --- модель: битый файл кэша в setThumb ----------------------------------
bad = str(thumbs / "bad.jpg")
with open(bad, "wb") as f:
    f.write(b"junk")
win.model.photoAt(0)["thumb"] = bad
win.model._pixmaps.pop(str(img), None)
win.model.setThumb(str(img), bad, 64, 48, "")
check(win.model.photoAt(0)["thumb"] is None, "битый кэш сбрасывает thumb в None")
check(str(img) not in win.model._pixmaps, "битый кэш не попал в pixmap-кэш")

# --- лимит попыток и retryThumb ------------------------------------------
ghost = str(src / "ghost.jpg")
m = PhotoListModel(str(thumbs), thumb_size=64)
reqs = []
m.thumbRequested.connect(lambda p, e, s: reqs.append(p))
m.setPhotos([{"path": ghost, "folder": str(src), "name": "ghost.jpg",
              "size": 1, "mtime": 1, "thumb": None}])
check(len(reqs) == 1, "первый запрос эскиза отправлен")
m.markThumbFailed(ghost)
check(ghost not in m._pending, "после сбоя запрос снят с ожидания")
check(m.retryThumb(ghost), "повтор после сбоя разрешён")
check(len(reqs) == 2, "второй запрос отправлен")
m.markThumbFailed(ghost)
check(m.retryThumb(ghost), "второй повтор разрешён")
check(len(reqs) == 3, "третий запрос отправлен")
m.markThumbFailed(ghost)
check(not m.retryThumb(ghost), "после лимита попыток повтор запрещён")
check(len(reqs) == MAX_THUMB_ATTEMPTS, f"всего {MAX_THUMB_ATTEMPTS} запроса")

# --- setPhotos (та же идентичность) дозапрашивает недостающие превью -----
m2 = PhotoListModel(str(thumbs), thumb_size=64)
reqs2 = []
m2.thumbRequested.connect(lambda p, e, s: reqs2.append(p))
row = {"path": ghost, "folder": str(src), "name": "ghost.jpg",
       "size": 1, "mtime": 1, "thumb": None}
m2.setPhotos([dict(row)])
m2.markThumbFailed(ghost)
check(ghost not in m2._pending, "запрос провалился и снят")
m2.setPhotos([dict(row)])
check(ghost in m2._pending, "повторная загрузка дозапросила превью")
check(len(reqs2) == 2, "отправлен повторный запрос")

# --- сбой записи в базу не оставляет карточку без превью ------------------
win.model._pixmaps.pop(str(img), None)
win.model.photoAt(0)["thumb"] = None


def boom(*args, **kwargs):
    raise RuntimeError("database locked")


orig_meta = win.catalog.update_photo_meta
win.catalog.update_photo_meta = boom
try:
    win._on_thumb_ready(str(img), dest, 64, 48, "")
finally:
    win.catalog.update_photo_meta = orig_meta
check(str(img) in win.model._pixmaps, "превью показано даже при сбое базы")
check(win.model.photoAt(0)["width"] == 64, "метаданные обновлены в модели")
check(win.model.photoAt(0)["thumb"] == dest, "путь кэша обновлён")

# --- фоновая генерация через воркер (queued invokeMethod) ----------------
y = src / "y.jpg"
Image.new("RGB", (60, 40), (10, 90, 10)).save(y, "JPEG", quality=90)
y_dest = thumb_dest_for(win.thumbs_dir, str(y), int(y.stat().st_mtime), 96)
win._on_thumb_requested(str(y), "", 96)
deadline = time.time() + 8
while not os.path.exists(y_dest) and time.time() < deadline:
    app.processEvents()
    time.sleep(0.02)
app.processEvents()
check(os.path.exists(y_dest), "эскиз сгенерирован в фоне (интерфейс не занят)")
check(not QPixmap(y_dest).isNull(), "сгенерированный эскиз валиден")

# --- битый файл кэша → перегенерация из обработчика окна -----------------
with open(y_dest, "wb") as f:
    f.write(b"corrupt cache")
win._on_thumb_requested(str(y), y_dest, 96)
deadline = time.time() + 8
while QPixmap(y_dest).isNull() and time.time() < deadline:
    app.processEvents()
    time.sleep(0.02)
app.processEvents()
check(not QPixmap(y_dest).isNull(), "битый кэш перегенерирован в фоне")

# --- кросс-размерное переиспользование кэша ------------------------------
# в кэше миниатюра крупного размера (96), запрошен 64 — показываем её
# сразу, без регенерации из оригинала (для 6000×4000 она заметно долгая)
z = src / "z.jpg"
Image.new("RGB", (300, 200), (30, 30, 200)).save(z, "JPEG", quality=90)
win.catalog.upsert_photos([
    {"path": str(z), "folder": str(src), "name": "z.jpg",
     "size": z.stat().st_size, "mtime": int(z.stat().st_mtime)},
])
big96 = str(thumbs / "z_big96.jpg")
imaging.process_image(str(z), big96, 96)
win._on_thumb_requested(str(z), big96, 64)
pm = win.model.thumbPixmap(str(z))
check(pm is not None and not pm.isNull(), "крупный кэш переиспользован под меньший размер")
check(pm is not None and max(pm.width(), pm.height()) == 96, "показан кэш 96px, не оригинал")
z_dest64 = thumb_dest_for(win.thumbs_dir, str(z), int(z.stat().st_mtime), 64)
check(not os.path.exists(z_dest64), "миниатюра 64px не генерировалась")

# кэш мельче запрошенного — только регенерация из оригинала
small32 = str(thumbs / "z_small32.jpg")
imaging.process_image(str(z), small32, 32)
win.model._pixmaps.pop(str(z), None)
win._on_thumb_requested(str(z), small32, 96)
z_dest96 = thumb_dest_for(win.thumbs_dir, str(z), int(z.stat().st_mtime), 96)
deadline = time.time() + 8
while not os.path.exists(z_dest96) and time.time() < deadline:
    app.processEvents()
    time.sleep(0.02)
check(os.path.exists(z_dest96), "мелкий кэш не переиспользуется — генерация из оригинала")
# прокачать события: queued thumbReady должен дописать путь в базу
deadline = time.time() + 2
while time.time() < deadline:
    app.processEvents()
    time.sleep(0.02)

# --- размер карточек персистится в настройках ------------------------------
old_size = win.settings.value("thumb_size")
win._set_thumb_size("large")
check(win.settings.value("thumb_size") == "large", "размер карточек сохранён в настройках")
win2 = MainWindow(tmp / "data")
check(win2._thumb_size_key == "large", "размер карточек восстановлен при старте")
check(win2.model.thumb_size == 400, "восстановленный размер в пикселях")
win2.close()
if old_size is None:
    win.settings.remove("thumb_size")
else:
    win.settings.setValue("thumb_size", old_size)

# --- уборка файлов-сирот кэша миниатюр -------------------------------------
orphan_old = Path(win.thumbs_dir) / "orphan_old.jpg"
orphan_new = Path(win.thumbs_dir) / "orphan_new.jpg"
imaging.process_image(str(img), str(orphan_old), 32)
imaging.process_image(str(img), str(orphan_new), 32)
old_ts = time.time() - 48 * 3600
os.utime(orphan_old, (old_ts, old_ts))
# z_dest96 записан в базу (update_photo_meta при width>0) — ссылка должна
# сохраниться, хотя файлу «по возрасту» больше суток
os.utime(z_dest96, (old_ts, old_ts))
check(z_dest96 in win.catalog.referenced_thumbs(), "путь миниатюры записан в базу")
win._cleanup_orphan_thumbs()
check(not orphan_old.exists(), "файл-сирота старше суток удалён")
check(orphan_new.exists(), "свежий файл-сирота не тронут (возможна гонка)")
check(os.path.exists(z_dest96), "файл, на который ссылается база, сохранён")

# --- дозапрос эскиза, вытесненного из кеша (ensureThumb) -------------------
m3 = PhotoListModel(str(thumbs), thumb_size=64)
reqs3 = []
m3.thumbRequested.connect(lambda p, e, s: reqs3.append(p))
m3.setPhotos([{"path": str(y), "folder": str(src), "name": "y.jpg",
               "size": y.stat().st_size, "mtime": int(y.stat().st_mtime),
               "thumb": None}])
m3.setThumb(str(y), y_dest, 40, 60, "")
check(str(y) in m3._pixmaps, "эскиз закеширован")
m3._pixmaps.pop(str(y), None)  # имитация вытеснения по лимиту кеша
n_before = len(reqs3)
m3.ensureThumb(0)
check(len(reqs3) == n_before + 1, "ensureThumb дозапросил вытесненный эскиз")
m3.ensureThumb(99)  # строка вне диапазона — без запроса и без исключения
check(len(reqs3) == n_before + 1, "ensureThumb с неверной строкой не падает")

# --- фолбэк на кэш меньшего размера при сбое генерации ---------------------
fb = src / "fb.jpg"
Image.new("RGB", (200, 150), (90, 60, 30)).save(fb, "JPEG", quality=85)
fb_thumb = str(thumbs / "fb_small.jpg")
imaging.process_image(str(fb), fb_thumb, 32)
m4 = PhotoListModel(str(thumbs), thumb_size=128)
m4.setPhotos([{"path": str(fb), "folder": str(src), "name": "fb.jpg",
               "size": fb.stat().st_size, "mtime": int(fb.stat().st_mtime),
               "thumb": None}])
m4.markThumbFailed(str(fb))  # генерация из оригинала провалилась
# в базе остаётся старый кэш меньшего размера — именно его показываем
m4.photoAt(0)["thumb"] = fb_thumb
check(m4.fallbackToCachedThumb(str(fb)), "фолбэк на кэш при сбое сработал")
pm_fb = m4.thumbPixmap(str(fb))
check(pm_fb is not None and not pm_fb.isNull(), "карточка получила pixmap из кэша")
check(m4.photoAt(0)["thumb"] == fb_thumb, "путь кэша в модели не изменился")
check(m4._thumb_attempts.get(str(fb), 0) == 1, "счётчик попыток не сброшен фолбэком")
check(not m4.retryThumb(str(fb)), "повтор не идёт — pixmap уже есть")

# --- кеш LRU: обращение удерживает pixmap от вытеснения --------------------
p1, p2 = src / "l1.jpg", src / "l2.jpg"
Image.new("RGB", (60, 40), (1, 2, 3)).save(p1, "JPEG")
Image.new("RGB", (60, 40), (4, 5, 6)).save(p2, "JPEG")
d1 = str(thumbs / "l1.jpg")
d2 = str(thumbs / "l2.jpg")
imaging.process_image(str(p1), d1, 64)
imaging.process_image(str(p2), d2, 64)
m5 = PhotoListModel(str(thumbs), thumb_size=64)
m5.setPhotos([
    {"path": str(p1), "folder": str(src), "name": "l1.jpg",
     "size": p1.stat().st_size, "mtime": int(p1.stat().st_mtime), "thumb": d1},
    {"path": str(p2), "folder": str(src), "name": "l2.jpg",
     "size": p2.stat().st_size, "mtime": int(p2.stat().st_mtime), "thumb": d2},
])
m5.setThumb(str(p1), d1, 0, 0, "")
m5.setThumb(str(p2), d2, 0, 0, "")
check(list(m5._pixmaps) == [str(p1), str(p2)], "порядок кеша по записи")
m5.data(m5.index(0, 0), PhotoListModel.PixmapRole)  # видна карточка p1
check(list(m5._pixmaps)[-1] == str(p1), "доступ перенёс pixmap в конец LRU")

win.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
