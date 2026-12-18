"""Контекстное меню сетки (ПКМ по фото): открыть папку, теги, свойства, удалить.

- правый клик по фото вне выделения — выделить его;
- пункты: «Открыть папку», «Теги…», «Оценка», «Свойства», «В Корзину» и т.д.;
- «Открыть папку» открывает папку фото под курсором;
- «Теги» открывает диалог с выделенными путями;
- «Свойства» открывает PropertiesDialog с выделенными путями;
- «Удалить» уходит в штатное удаление выделенных;
- по заголовку папки и пустому месту меню не показывается.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main_window as mw  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from app.models import ROW_PHOTO  # noqa: E402
from app.views.properties import PropertiesDialog  # noqa: E402
from app.views.tags import TagsDialog  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


def pump(seconds: float):
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def make(path, color=(10, 20, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), color).save(path, "JPEG", quality=90)


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_ctx_"))
root = tmp / "lib"
make(root / "x.jpg")
make(root / "y.jpg")

win = MainWindow(tmp / "data")
win.show()
pump(0.3)
print("WIN READY", flush=True)
win._scan_root(str(root), select=True)
pump(1.5)
print("SCANNED", flush=True)
xp = os.path.normpath(str(root / "x.jpg"))
yp = os.path.normpath(str(root / "y.jpg"))
print("PATHS", xp, yp, flush=True)


def pos_of(path: str) -> QPoint:
    """Точка внутри карточки фото (координаты viewport — как у сигнала)."""
    row = win.model.photoRows()[win.model.paths().index(path)]
    return win.grid.visualRect(win.model.index(row, 0)).center()


# --- перехват меню: записать пункты и «нажать» нужный ----------------------
menus: list[list[str]] = []
chosen_text = [None]  # какой пункт вернуть (None — просто показать меню)
orig_exec = mw.QMenu.exec


def fake_exec(self, *args, **kwargs):
    menus.append([a.text() for a in self.actions() if a.text()])
    for act in self.actions():
        if act.text() == chosen_text[0]:
            return act
    return None


mw.QMenu.exec = fake_exec

# выделить только x
sel = win.grid.selectionModel()
row_x = win.model.photoRows()[win.model.paths().index(xp)]
idx_x = win.model.index(row_x, 0)
sel.select(idx_x, sel.SelectionFlag.ClearAndSelect | sel.SelectionFlag.Rows)
pump(0.05)

# --- ПКМ по y (вне выделения): выделение переходит, пункты на месте --------
print("BEFORE MENU 1", flush=True)
_pp = pos_of(yp)
print("POS", _pp.x(), _pp.y(), flush=True)
win._on_grid_context_menu(_pp)
print("AFTER MENU 1", flush=True)
check(
    win._selected_photo_paths() == [yp],
    f"ПКМ по другому фото: выделение перешло на него (got {win._selected_photo_paths()})",
)
check(
    menus and menus[-1] == [
        "Открыть папку", "Показать в проводнике", "Теги…", "Оценка",
        "Переименовать", "Переместить в…", "Свойства", "В Корзину",
    ],
    f"пункты меню (got {menus[-1] if menus else None})",
)

# --- «Открыть папку» → папка фото под курсором ----------------------------
opened: list[str] = []
win._open_folder_in_explorer = lambda p: opened.append(os.path.normpath(p))
chosen_text[0] = "Открыть папку"
win._on_grid_context_menu(pos_of(yp))
check(
    opened == [os.path.dirname(yp)],
    f"«Открыть папку»: открыта папка y.jpg (got {opened})",
)

# --- «Теги» → диалог с выделенными путями ---------------------------------
opened_dlg: list[list[str]] = []
orig_te = TagsDialog.exec


def fake_te(self):
    opened_dlg.append(list(self._paths))
    return QDialog.DialogCode.Rejected  # ничего не применяем


TagsDialog.exec = fake_te
try:
    chosen_text[0] = "Теги…"
    win._on_grid_context_menu(pos_of(yp))
finally:
    TagsDialog.exec = orig_te
check(
    opened_dlg == [[yp]],
    f"«Теги»: диалог получил выделение (got {opened_dlg})",
)

# --- «Свойства» → PropertiesDialog с выделенными путями -------------------
prop_calls: list[list[str]] = []
orig_pe = PropertiesDialog.exec


def fake_pe(self):
    prop_calls.append(list(self._paths))
    return QDialog.DialogCode.Rejected  # ничего не применяем


PropertiesDialog.exec = fake_pe
try:
    chosen_text[0] = "Свойства"
    win._on_grid_context_menu(pos_of(yp))
finally:
    PropertiesDialog.exec = orig_pe
check(
    prop_calls == [[yp]],
    f"«Свойства»: диалог получил выделение (got {prop_calls})",
)

# --- «Удалить» → штатное удаление выделенных ------------------------------
del_calls: list[int] = []
win._delete_selected = lambda: del_calls.append(1)
chosen_text[0] = "В Корзину"
win._on_grid_context_menu(pos_of(yp))
check(del_calls == [1], f"«Удалить»: вызвано удаление выделенных (got {del_calls})")
del win.__dict__["_delete_selected"]  # вернуть штатный метод класса

# --- выделенная группа не сбрасывается: ПКМ по фото из выделения ----------
sel.select(idx_x, sel.SelectionFlag.Select | sel.SelectionFlag.Rows)
pump(0.05)
check(
    set(win._selected_photo_paths()) == {xp, yp},
    f"оба фото выделены (got {win._selected_photo_paths()})",
)
chosen_text[0] = None
win._on_grid_context_menu(pos_of(yp))
check(
    set(win._selected_photo_paths()) == {xp, yp},
    "ПКМ по фото из выделения: группа не сбрасывается",
)

# --- заголовок папки и пустое место: меню нет -----------------------------
menus.clear()
win._load_overview()
pump(0.2)
hdr = next(
    (r for r in range(win.model.rowCount()) if win.model.kindAt(r) != ROW_PHOTO),
    None,
)
check(hdr is not None, "в обзоре есть заголовок папки")
if hdr is not None:
    pos_h = win.grid.visualRect(win.model.index(hdr, 0)).center()
    win._on_grid_context_menu(pos_h)
    check(not menus, "ПКМ по заголовку папки: меню не показывается")

menus.clear()
# за пределами сетки → indexAt недействителен
win._on_grid_context_menu(QPoint(-50, -50))
check(not menus, "ПКМ по пустому месту: меню не показывается")

mw.QMenu.exec = orig_exec

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
