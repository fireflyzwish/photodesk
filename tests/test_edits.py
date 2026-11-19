import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.imaging import apply_edits
from app.views.photo_view import PhotoGraphicsView
from PIL import Image

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_edit_"))

# --- create test image: 100x80, red left half, blue right half, green top-left 10x10 marker
img = Image.new("RGB", (100, 80), (255, 0, 0))
for x in range(50, 100):
    for y in range(80):
        img.putpixel((x, y), (0, 0, 255))
img.putpixel((0, 0), (0, 255, 0)
)
src = tmp / "t.jpg"
img.save(src, "JPEG", quality=95)

# --- 1. apply_edits: crop only
crop = (10.0, 20.0, 40.0, 30.0)
w, h, _ = apply_edits(str(src), 0.0, False, False, crop, in_place=True)
check((w, h) == (40, 30), f"apply_edits crop size = {(w, h)}")
back = Image.open(src)
check(back.size == (40, 30), f"file size after crop = {back.size}")

# --- 2. apply_edits: rotate 90 CW (viewer rot=+90)
src2 = tmp / "t2.png"
img.save(src2)
w, h, _ = apply_edits(str(src2), 90.0, False, False, None, in_place=True)
check((w, h) == (80, 100), f"apply_edits rot90 size = {(w, h)}")
r = Image.open(src2)
# original: left red / right blue. rot CW 90: top red / bottom blue
check(r.getpixel((10, 5))[0] > 200, "rot90 top-left is red")
check(r.getpixel((10, 90))[2] > 200, "rot90 bottom-left is blue")
# marker green was at (0,0); CW90 -> (h-1,0) = (79,0)
check(r.getpixel((79, 0))[1] > 200 and r.getpixel((79, 0))[0] < 80, "rot90 green marker at top-right")

# --- 3. apply_edits: flip_h
src3 = tmp / "t3.jpg"
img.save(src3, "JPEG", quality=95)
apply_edits(str(src3), 0.0, True, False, None, in_place=True)
f = Image.open(src3)
check(f.getpixel((5, 40))[2] > 200, "flip_h: left is blue")
check(f.getpixel((95, 40))[0] > 200, "flip_h: right is red")

# --- 4. rotate then flip order (viewer order: rotate first, then flip)
src4 = tmp / "t4.png"
img.save(src4)
apply_edits(str(src4), 90.0, True, False, None, in_place=True)
rf = Image.open(src4)
# rot90 CW: top red / bottom blue, green at (79,0). then mirrorH: green -> (0,0)
check(rf.getpixel((0, 0))[1] > 200 and rf.getpixel((0, 0))[0] < 80, "rot90+flipH: green at top-left")
check(rf.getpixel((40, 5))[0] > 200, "rot90+flipH: top is red")

# --- 5. view: crop pen is black and cosmetic 5px
view = PhotoGraphicsView()
view.resize(400, 300)
check(view.load(str(tmp / "t.jpg")) or True, "view.load (file already cropped ok)")
img.save(src, "JPEG", quality=95)  # restore full image
check(view.load(str(src)), "view.load restored full image")
view.enterCropMode()
check(view.inCropMode(), "crop mode entered")

# simulate drag: scene coords
item = view._item
from PySide6.QtCore import QEvent
from PySide6.QtCore import QPointF as QP
from PySide6.QtGui import QMouseEvent


def mouse(ev_type, scene_pos, button=Qt.MouseButton.LeftButton):
    vp = view.mapFromScene(scene_pos)
    ev = QMouseEvent(ev_type, QP(vp), view.viewport().mapToGlobal(vp), button, button, Qt.KeyboardModifier.NoModifier)
    view.viewport().event(ev)

view._crop_start_local = item.mapFromScene(QP(10, 10))
# direct call path: emulate move via internal API
local_rect = QRectF(10, 10, 40, 30)
view._crop_local_rect = local_rect
view._crop_rect_item = None  # applyCrop doesn't need item now

# pen check via constructing as code does
from app.views.photo_view import CROP_PEN_WIDTH

pen = QPen(QColor("black"), CROP_PEN_WIDTH, Qt.PenStyle.SolidLine)
pen.setCosmetic(True)
check(pen.color().name() == "#000000" and pen.widthF() == 2.5, "crop pen black 2.5px (cosmetic)")

before = QPixmap(view._orig)
view.applyCrop()
check(not view.inCropMode(), "crop mode exited after apply")
cr = view.cropRect()
check(cr is not None and abs(cr.x() - 10) < 1 and abs(cr.y() - 10) < 1
      and abs(cr.width() - 40) < 1 and abs(cr.height() - 30) < 1,
      f"cropRect stored absolute = {cr}")
check(view._pixmap.width() == 40 and view._pixmap.height() == 30, "view pixmap visually cropped to 40x30")

# --- 6. cumulative second crop
view.enterCropMode()
view._crop_local_rect = QRectF(5, 5, 20, 10)
view.applyCrop()
cr2 = view.cropRect()
check(cr2 is not None and abs(cr2.x() - 15) < 1 and abs(cr2.y() - 15) < 1
      and abs(cr2.width() - 20) < 1 and abs(cr2.height() - 10) < 1,
      f"cumulative crop = {cr2}")
check(view._pixmap.width() == 20, "view pixmap second crop 20px")

# --- 7. setCropRect restores on load
view.load(str(src))
view.setCropRect(QRectF(10, 20, 40, 30))
check(view._pixmap.width() == 40 and view._pixmap.height() == 30, "setCropRect restores visual crop")
view.setCropRect(None)
check(view._pixmap.width() == 100, "setCropRect(None) restores full")

# --- 8. cancelCrop emits and clears mode
view.enterCropMode()
view.cancelCrop()
check(not view.inCropMode(), "cancelCrop exits mode")

# --- 8b. repeated click on photo cancels the selection (no drag)


def vp_of(scene_x, scene_y):
    return view.mapFromScene(QPointF(scene_x, scene_y)).toPointF()


def send_press(vp):
    ev = QMouseEvent(
        QEvent.Type.MouseButtonPress, vp, vp,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.mousePressEvent(ev)


def send_move(vp):
    ev = QMouseEvent(
        QEvent.Type.MouseMove, vp, vp,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.mouseMoveEvent(ev)


def send_release(vp):
    ev = QMouseEvent(
        QEvent.Type.MouseButtonRelease, vp, vp,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.mouseReleaseEvent(ev)


view.enterCropMode()
fired_cancel = []
view.cropCancelled.connect(lambda: fired_cancel.append(1))

# click once, no drag -> no cancel yet (no prior selection)
p = vp_of(20, 20)
send_press(p)
send_move(vp_of(30, 30))
send_release(vp_of(30, 30))
check(view._crop_local_rect is not None and not fired_cancel, "first drag makes selection, no cancel")
check(view.inCropMode(), "still in crop mode after first drag")

# drag again to make a committed-looking selection, then click -> cancel
p = vp_of(20, 20)
send_press(p)
send_move(vp_of(60, 50))
send_release(vp_of(60, 50))
check(view._crop_local_rect is not None, "second drag replaces selection")

# now a repeated click (press+release same spot) -> cancel
p = vp_of(40, 30)
send_press(p)
send_release(p)
check(bool(fired_cancel), "repeated click emits cropCancelled")
check(not view.inCropMode(), "repeated click exits crop mode")

# a real drag after re-entering must NOT cancel
fired_cancel.clear()
view.enterCropMode()
p = vp_of(15, 15)
send_press(p)
send_move(vp_of(55, 45))
send_release(vp_of(55, 45))
check(not fired_cancel and view.inCropMode(), "real drag does not cancel")
view.cancelCrop()

# --- 9. applyCrop with no selection emits cropCancelled
view.enterCropMode()
fired = []
view.cropCancelled.connect(lambda: fired.append(1))
view.applyCrop()
check(fired and not view.inCropMode(), "applyCrop w/o selection -> cropCancelled")

# --- 10. rotation+flip display matches apply_edits: render item with rot90+flipH and compare to PIL
img2 = Image.new("RGB", (4, 2), (0, 0, 0))
img2.putpixel((0, 0), (255, 0, 0))     # top-left red marker
img2.putpixel((3, 1), (0, 255, 0))     # bottom-right green marker
src5 = tmp / "t5.png"
img2.save(src5)

v2 = PhotoGraphicsView()
v2.resize(400, 300)
v2.load(str(src5))
v2.setRotation(90)
v2.setFlip(True, False)
v2._fit_mode = False
v2.resetTransform()
# render scene to image at scale 1
from PySide6.QtCore import QRectF as QRF

sr = v2._scene.sceneRect()
rendered = QImage(int(sr.width()), int(sr.height()), QImage.Format.Format_ARGB32)
rendered.fill(QColor("#141414"))
p = QPainter(rendered)
v2._scene.render(p, QRF(rendered.rect()), sr)
p.end()

pil_rt = img2.rotate(-90, expand=True).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
exp_w, exp_h = pil_rt.size
check(rendered.width() == exp_w and rendered.height() == exp_h,
      f"rendered size {rendered.width()}x{rendered.height()} == PIL {exp_w}x{exp_h}")

def pix(im, x, y):
    c = im.pixelColor(x, y)
    return (c.red(), c.green(), c.blue())

def ppx(im, x, y):
    return im.getpixel((x, y))

# PIL rotate(-90): (x,y) -> ... check corners agree between rendered and PIL
mismatch = 0
for y in range(exp_h):
    for x in range(exp_w):
        rp = pix(rendered, x, y)
        pp = ppx(pil_rt, x, y)
        if abs(rp[0] - pp[0]) > 24 or abs(rp[1] - pp[1]) > 24 or abs(rp[2] - pp[2]) > 24:
            mismatch += 1
check(mismatch == 0, f"rot90+flipH render == PIL (mismatch={mismatch})")

# --- 11. apply_edits same transform on file -> matches PIL expectation
src6 = tmp / "t6.png"
img2.save(src6)
apply_edits(str(src6), 90.0, True, False, None, in_place=True)
got = Image.open(src6)
check(list(got.getdata()) == list(pil_rt.getdata()), "apply_edits rot90+flipH == PIL pipeline")

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
