import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app.main_window as mw
from app.main_window import MainWindow
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


def pump(seconds: float):
    """Прокрутить event loop указанный интервал."""
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


tmp = Path(tempfile.mkdtemp(prefix="pd_ui_"))
src = tmp / "photos"
(src / "trip" / "day1").mkdir(parents=True)
(src / "other").mkdir()


def make(path, color):
    Image.new("RGB", (32, 24), color).save(path, "JPEG", quality=90)


make(src / "trip" / "day1" / "a.jpg", (200, 0, 0))
make(src / "trip" / "day1" / "b.jpg", (0, 200, 0))
make(src / "other" / "c.jpg", (0, 0, 200))

app = QApplication.instance() or QApplication([])
win = MainWindow(tmp / "data")
check(
    mw.AUTO_SCAN_DELAY_MS >= 10000,
    f"мягкий старт: первый авто-скан отложен ({mw.AUTO_SCAN_DELAY_MS} мс)",
)
win.show()
pump(0.2)

# ------------------------------------------------------- пользователь открыл папку
win._scan_root(str(src), select=True)
pump(1.0)
check(win._current_folder is not None, "после открытия текущая папка выбрана")
current_before = win._current_folder
roots = win.catalog.list_roots()
check(any(r["path"] == os.path.normpath(str(src)) for r in roots), "корень добавлен в roots (mode always)")
check(roots and roots[0]["mode"] == "always", "новый корень получает режим 'always'")

# пользователь зашёл в подпапку и ввёл поиск
win._on_folder_selected(os.path.normpath(str(src / "trip" / "day1")))
pump(0.3)
check(win._current_folder.endswith("day1"), "выбрана подпапка day1")
win._search_text = "a"
win.search.setText("a")
win._flush_search()  # поиск с паузой: выполнить сразу
selected_before = win._current_folder
search_before = win._search_text

# ------------------------------------------------- фоновый скан того же корня
win._scan_root(str(src), select=False)
pump(1.5)
check(win._current_folder == selected_before,
      f"фоновый скан не сменил текущую папку ({win._current_folder!r})")
check(win._search_text == search_before, "фоновый скан не сбросил поиск")
check(win.search.text() == "a", "поле поиска не очищено")

# ------------------------------------------------- _auto_scan по корням 'always'
win.catalog.add_root(os.path.normpath(str(src / "other")), "off")
win._auto_scan()
pump(1.5)
r_modes = {r["path"]: r["mode"] for r in win.catalog.list_roots()}
off_root = os.path.normpath(str(src / "other"))
scan_roots = {p for p, m in r_modes.items() if m == "always"}
check(off_root not in scan_roots, "корень 'off' не попал в авто-скан")
check(win._current_folder == selected_before, "_auto_scan не перехватил выбор")

# ------------------------------------------------- авто-скан нашёл новый файл
make(src / "trip" / "day1" / "new.jpg", (90, 90, 90))
win._search_text = ""
win.search.blockSignals(True)
win.search.clear()
win.search.blockSignals(False)
win._auto_scan()
pump(2.0)
paths = set(win.model.paths())
check(any(p.endswith("new.jpg") for p in paths), "авто-скан подхватил новое фото в открытой папке")

# ------------------------------------------------- фоновый скан не гасит видимость
win._search_text = "new"
win.search.setText("new")
win._flush_search()  # поиск с паузой: выполнить сразу
win._scan_root(str(src), select=False)
pump(1.5)
check(win._search_text == "new" and win.search.text() == "new", "поиск сохранён после фонового скана")

win.close()
pump(0.3)

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
