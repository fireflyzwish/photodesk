"""Дерево папок и индикатор обновления базы главного окна.

- папки с 0 фото скрываются: в «Списке папок» — без своих фото,
  в «Древе папок» — с пустым поддеревом;
- родитель в древе показывает всю сумму поддерева (PhotoScape X: 6+265+199);
- записи папок вне корней (осиротевшие, например Downloads) не показываются
  и вычищаются из базы при запуске;
- индикатор обновления базы — в нижней строке состояния главного окна.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog
from app.main_window import MainWindow
from PIL import Image
from PySide6.QtWidgets import QApplication

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])

# --- каталог: prune_outside_roots -------------------------------------------
tmp = Path(tempfile.mkdtemp(prefix="pd_prune_"))
cat = Catalog(tmp / "c.db")
root = tmp / "Pictures"
(root / "sub").mkdir(parents=True)
cat.add_root(str(root))
conn = cat._conn()
conn.executemany(
    "INSERT INTO folders(path,parent,name,photo_count) VALUES(?,?,?,?)",
    [
        (str(root), str(tmp), "Pictures", 1),
        (str(root / "sub"), str(root), "sub", 2),
        (str(tmp), None, tmp.name, 0),  # предок корня — остаётся
        (str(tmp / "Downloads"), str(tmp), "Downloads", 0),  # сирота — удаляется
    ],
)
conn.commit()
conn.close()
n = cat.prune_outside_roots()
check(n == 1, f"prune_outside_roots удаляет одну сироту (got {n})")
paths = [f["path"] for f in cat.get_folders()]
check(str(tmp / "Downloads") not in paths, "Downloads удалён из базы")
check(str(root) in paths and str(root / "sub") in paths, "корни остались")
check(str(tmp) in paths, "предок корня остался")
check(cat.prune_outside_roots() == 0, "повторный вызов — чисто")

# без корней prune ничего не трогает
cat2 = Catalog(tmp / "c2.db")
conn = cat2._conn()
conn.execute(
    "INSERT INTO folders(path,parent,name,photo_count) VALUES(?,?,?,?)",
    (str(tmp), None, "x", 0),
)
conn.commit()
conn.close()
check(cat2.prune_outside_roots() == 0, "без корней prune не работает")
check(bool(cat2.get_folders()), "строка без корней сохранена")

# --- главное окно: фильтр дерева + индикатор --------------------------------
tmp2 = Path(tempfile.mkdtemp(prefix="pd_ind_"))
lib = tmp2 / "Pictures"
(lib / "Screenshots").mkdir(parents=True)
for i in range(3):
    Image.new("RGB", (40, 30), (i * 40, 9, 9)).save(lib / f"p{i}.jpg")
Image.new("RGB", (40, 30), (7, 7, 7)).save(lib / "Screenshots" / "s.jpg")
# осиротевшая строка — как Downloads в старой базе
dl = tmp2 / "Downloads"
dl.mkdir()
Image.new("RGB", (40, 30), (1, 2, 3)).save(dl / "d.jpg")

win = MainWindow(tmp2)
conn = win.catalog._conn()
conn.execute(
    "INSERT INTO folders(path,parent,name,photo_count) VALUES(?,?,?,?)",
    (str(dl), str(tmp2), "Downloads", 0),
)
conn.commit()
conn.close()

win.catalog.add_root(str(lib))
win._scan_root(str(lib), select=False)
check(bool(win._scanning_roots), "скан корня запущен")
check(
    not win._scan_lbl.isHidden(),
    "индикатор обновления базы виден во время скана",
)
check(
    win._scan_lbl.text().startswith("Сканирование"),
    f"подпись индикатора (got {win._scan_lbl.text()!r})",
)

end = time.monotonic() + 15
while win._scanning_roots and time.monotonic() < end:
    app.processEvents()
    time.sleep(0.02)
check(not win._scanning_roots, "скан завершился")
check(
    "Сканирование завершено" in win._scan_lbl.text(),
    f"после скана — «Сканирование завершено…» (got {win._scan_lbl.text()!r})",
)

vis = {f["path"] for f in win._visible_folders()}
check(
    str(lib) in vis and str(lib / "Screenshots") in vis,
    f"корень и его папки в дереве (got {vis})",
)
check(str(dl) not in vis, f"осиротевший Downloads не показывается (got {vis})")
check(str(tmp2) not in vis, "предок корня не показывается в дереве")


def find_item(name):
    for it in win.tree.materialize_all() or win.tree._iter_items():
        if it.text(0) == name:
            return it
    return None


pics = find_item("Pictures")
check(pics is not None, "Pictures присутствует в дереве")
if pics is not None:
    check(
        pics.text(1) == "(4)",
        f"Pictures показывает сумму поддерева 3+1 (got {pics.text(1)!r})",
    )

# индикатор «Чтение папки…» при быстром скане при открытии папки
win._load_folder(str(lib))
check(
    "Чтение папки" in win._scan_lbl.text(),
    f"подпись «Чтение папки…» (got {win._scan_lbl.text()!r})",
)
end = time.monotonic() + 10
while win._reading_dirs and time.monotonic() < end:
    app.processEvents()
    time.sleep(0.02)
check(not win._reading_dirs, "чтение папки завершилось")

# режим списка: папки без своих фото скрыты
win._set_tree_mode("list")
names = {it.text(0) for it in win.tree.materialize_all() or win.tree._iter_items()}
check(
    names == {"Pictures", "Screenshots"},
    f"список: только папки со своими фото (got {names})",
)
win._set_tree_mode("tree")

win.catalog.prune_outside_roots()
paths = [f["path"] for f in win.catalog.get_folders()]
check(str(dl) not in paths, "запуск окна вычистил Downloads из базы")

win.close()
app.processEvents()

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
