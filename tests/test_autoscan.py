import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog import Catalog
from app.views.folder_manager import FolderManagerDialog
from app.workers import Worker
from PIL import Image

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


tmp = Path(tempfile.mkdtemp(prefix="pd_sync_"))
src = tmp / "photos"
(src / "a" / "b").mkdir(parents=True)
(src / "c").mkdir()


def make(path, color):
    Image.new("RGB", (32, 24), color).save(path, "JPEG", quality=90)


make(src / "a" / "one.jpg", (200, 0, 0))
make(src / "a" / "two.jpg", (0, 200, 0))
make(src / "a" / "b" / "three.jpg", (0, 0, 200))
make(src / "c" / "four.jpg", (200, 200, 0))

db = tmp / "catalog.db"
cat = Catalog(db)

# ---------------------------------------------------------------- roots CRUD
cat.add_root(str(src))
roots = cat.list_roots()
check(len(roots) == 1 and roots[0]["mode"] == "always", "add_root + list_roots")
cat.add_root(str(src), "off")  # не должен перезаписать существующий режим
check(cat.list_roots()[0]["mode"] == "always", "add_root не перетирает режим")
cat.set_root_mode(str(src), "once")
check(cat.list_roots()[0]["mode"] == "once", "set_root_mode")
cat.set_root_mode(str(src), "always")

# ------------------------------------------------------- worker.scanRoot (полный)
scanned = {}
worker = Worker(str(tmp / "thumbs"), str(db))
worker.folderScanned.connect(lambda r, c: scanned.update({r: c}))
worker.scanRoot(str(src))
check(str(src) in scanned, "scanRoot эмитит folderScanned")
_total = sum(scanned[str(src)].values())
check(_total == 4, f"counts: 4 фото (got {_total})")

photos_a = cat.get_photos(str(src / "a"))
check({p["name"] for p in photos_a} == {"one.jpg", "two.jpg"}, "sync_folder добавил photos в a")
photos_b = cat.get_photos(str(src / "a" / "b"))
check(len(photos_b) == 1 and photos_b[0]["name"] == "three.jpg", "sync_folder добавил photos в a/b")

# ------------------------------------------------- инкрементальность: без изменений
worker.scanRoot(str(src))
photos_a2 = cat.get_photos(str(src / "a"))
check(
    [(p["path"], p["mtime"]) for p in photos_a] == [(p["path"], p["mtime"]) for p in photos_a2],
    "повторный скан не трогает неизменённые файлы",
)

# ------------------------------------------------------ изменение файла (mtime/size)
make(src / "a" / "one.jpg", (1, 2, 3))  # другой цвет -> другой size/mtime
os.utime(src / "a" / "one.jpg", (time.time() + 100, time.time() + 100))
worker.scanRoot(str(src))
row = [p for p in cat.get_photos(str(src / "a")) if p["name"] == "one.jpg"][0]
st = (src / "a" / "one.jpg").stat()
check(row["size"] == st.st_size and row["mtime"] == int(st.st_mtime), "изменённый файл обновлён в БД")
check(row["thumb"] is None and row["width"] is None, "у изменённого файла сброшены thumb/width")

# ------------------------------------------------------------ удаление файла
os.remove(src / "c" / "four.jpg")
worker.scanRoot(str(src))
check(cat.get_photos(str(src / "c")) == [], "удалённый файл убран из БД")
_total = sum(scanned[str(src)].values())
check(_total == 3, f"counts после удаления: 3 (got {_total})")

# ------------------------------------------------------------ удаление папки
import shutil

shutil.rmtree(src / "a" / "b")
worker.scanRoot(str(src))
folders = {f["path"] for f in cat.get_folders()}
check(str(src / "a" / "b") not in folders, "пропавшая папка удалена из дерева (prune_missing_folders)")

# ------------------------------------------------------- sync_folder напрямую
added, updated, removed = cat.sync_folder(
    str(src / "c"),
    [
        {"path": str(src / "c" / "five.jpg"), "folder": str(src / "c"), "name": "five.jpg",
         "size": 100, "mtime": 1000},
        {"path": str(src / "c" / "six.jpg"), "folder": str(src / "c"), "name": "six.jpg",
         "size": 200, "mtime": 2000},
    ],
)
check((added, updated, removed) == (2, 0, 0), f"sync_folder: +2 (got {(added, updated, removed)})")
added, updated, removed = cat.sync_folder(
    str(src / "c"),
    [{"path": str(src / "c" / "five.jpg"), "folder": str(src / "c"), "name": "five.jpg",
      "size": 150, "mtime": 3000}],
)
check((added, updated, removed) == (0, 1, 1), f"sync_folder: 1 изменён, 1 удалён (got {(added, updated, removed)})")
check(len(cat.get_photos(str(src / "c"))) == 1, "после sync остался 1 файл")

# --------------------------------------------------- нормализация путей (прямые слэши)
cat.upsert_photos(
    [{"path": str(src / "c" / "five.jpg").replace("\\", "/"), "folder": str(src / "c").replace("\\", "/"),
      "name": "five.jpg", "size": 150, "mtime": 3000}]
)
check(len(cat.get_photos(str(src / "c"))) == 1, "нормализация: дублей при смене слэшей нет")

# ------------------------------------------------------------ менеджер папок
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

USER_ROLE = int(Qt.ItemDataRole.UserRole)
app = QApplication.instance() or QApplication([])
dlg = FolderManagerDialog(cat)
check(dlg.tree.topLevelItemCount() >= 1, "диалог показывает корни")
item = dlg.tree.topLevelItem(0)
dlg.tree.setCurrentItem(item)
path = item.data(0, USER_ROLE)
check(path == str(src), f"выбранный корень = {path!r}")

# Ручной запуск сканирования убран: остались только состав папок и режимы
btn_texts = [b.text() for b in dlg.findChildren(QPushButton)]
check("Обновить сейчас" not in btn_texts, f"нет кнопки «Обновить сейчас»: {btn_texts}")
check("Полное сканирование" not in btn_texts, f"нет кнопки «Полное сканирование»: {btn_texts}")
check("Добавить папку…" in btn_texts, "есть кнопка «Добавить папку…»")
check("Убрать из базы" in btn_texts, "есть кнопка «Убрать из базы»")
check(
    not any(b.isEnabled() and b.text() not in ("Добавить папку…", "Убрать из базы", "Готово")
            for b in dlg.findChildren(QPushButton)),
    "в правой колонке нет висящих активных кнопок",
)

# «Не сканировать» спрашивает подтверждение — отвечаем «Да» (offscreen)
_orig_question = QMessageBox.question
try:
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    dlg._mode_buttons["off"].setChecked(True)
finally:
    QMessageBox.question = _orig_question
check(cat.list_roots()[0]["mode"] == "off", "режим меняется через диалог")

cat.delete_root_content(str(src))
_photos_left = cat.get_photos(str(src / "a"))
check(_photos_left == [], f"delete_root_content удаляет photos (left={_photos_left})")
check(cat.get_folders() == [], "delete_root_content удаляет folders")
cat.remove_root(str(src))
check(cat.list_roots() == [], "remove_root")

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
